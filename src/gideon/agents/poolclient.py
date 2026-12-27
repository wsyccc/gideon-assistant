# -*- coding: utf-8 -*-
"""Client adapter for the account pool interface (pool repo docs/integration/mcp.md, gideon.md §10): Gideon's **only** channel to the cloud account pool.

The pool lives only on friday and serves all machines over MCP Streamable HTTP (stateless 2026-07-28); Gideon no longer imports `model_accounts` or
upgrades along with the pool. Apart from this module the repo ⛔ must not import model_accounts directly (locked by the AST check in `tests/test_pool_client.py`; files
left over during the migration are listed in `LEGACY_IMPORTERS`; delete a line per migrated piece, and once empty delete the venv dependency).

- Address: registry `fleet.machines.friday.mcp_http` (bind / port / path default /mcp) → env `GIDEON_POOL_MCP_URL` overrides;
  key: `GIDEON_POOL_MCP_KEY_FILE` → that registry entry's `key_file` → `~/.config/model-accounts/mcp.key` (0600, ⛔ never into logs / exceptions / repo).
- Unreachable (connection error / timeout / 5xx): raise `PoolUnreachable`. ⛔ No fallback to old local code, ⛔ no guessing accounts; the caller either errors out or
  passes `wait_s>0` to let this module back off and retry (doubling from 30 s, capped at 10 min; `BACKOFF_START_S` / `BACKOFF_CAP_S`), raising if still down at the deadline.
- Auth failure (401 / 403) raises `PoolAuthError` (no retry, changing the key is a human job); tool errors (`isError` / JSON-RPC error) raise `PoolToolError`.
- Write calls that cannot be sent (release ticket / report result): `send_or_spool` queues them locally first, `flush_spool` resends once connected (a late release only keeps in-flight usage a bit longer).
- The tool list is fetched live (`tools_list`); ⛔ do not cache tool parameters as code; this module only has thin wrappers callers need now, a new tool = one more line here.
"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

PROTOCOL = "2026-07-28"
DEFAULT_PATH = "/mcp"
DEFAULT_KEY_FILE = "~/.config/model-accounts/mcp.key"
DEFAULT_REGISTRY = "~/.config/model-accounts/registry.json"
URL_ENV = "GIDEON_POOL_MCP_URL"
KEY_FILE_ENV = "GIDEON_POOL_MCP_KEY_FILE"
REGISTRY_ENV = "MODEL_ACCOUNTS_REGISTRY"
TIMEOUT_S = 20.0
BACKOFF_START_S = 30.0
BACKOFF_CAP_S = 600.0

#: files still importing model_accounts directly during the migration (relative to repo root); ⛔ never add new ones. The list is now empty.
#: Follow-ups: account selection first moved for claude / dev cli / poolpick selection and order resolution
#: (poolpick's calibration read gate is now the hook shell sent by the pool, via MCP `calib_gate`); agy get-account / quota hit / slot switch already go through flow; drop the venv dependency once the list is empty (local_llm separately).
LEGACY_IMPORTERS: frozenset[str] = frozenset()

Transport = Callable[[str, Mapping[str, str], bytes, float], "tuple[int, str]"]


class PoolError(RuntimeError):
    """Base class for account pool interface errors."""


class PoolUnreachable(PoolError):
    """Connection error / timeout / 5xx: the pool is unreachable right now. ⛔ No "pick from a local snapshot anyway"."""


class PoolAuthError(PoolError):
    """401 / 403: key wrong or missing. A human changes the key; no retry."""


class PoolToolError(PoolError):
    """The tool ran but errored (`isError` / JSON-RPC error). `.detail` is the pool's original text (no keys)."""

    def __init__(self, tool: str, detail: Any):
        super().__init__(f"account pool tool {tool} failed: {str(detail)[:300]}")
        self.tool = tool
        self.detail = detail


# ---------------------------------------------------------------- address and key

def _registry_mcp_cell() -> dict:
    path = Path(os.path.expanduser(os.environ.get(REGISTRY_ENV) or DEFAULT_REGISTRY))
    try:
        reg = json.loads(path.read_text(encoding="utf-8"))
        cell = ((reg.get("fleet") or {}).get("machines") or {}).get("friday", {}).get("mcp_http") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return cell if isinstance(cell, dict) else {}


def endpoint() -> str:
    """Pool MCP address: env override → the registry's friday entry; neither raises PoolError (⛔ no hard-coded address)."""
    forced = os.environ.get(URL_ENV, "").strip()
    if forced:
        return forced
    cell = _registry_mcp_cell()
    bind, port = cell.get("bind"), cell.get("port")
    if not bind or not port or not str(port).isdigit():
        raise PoolError(f"cannot find the pool address: registry fleet.machines.friday.mcp_http has no bind / port and {URL_ENV} is unset")
    path = str(cell.get("path") or DEFAULT_PATH)
    return f"http://{bind}:{int(port)}{path if path.startswith('/') else '/' + path}"


def key_file() -> Path:
    forced = os.environ.get(KEY_FILE_ENV, "").strip()
    return Path(os.path.expanduser(forced or str(_registry_mcp_cell().get("key_file") or DEFAULT_KEY_FILE)))


def _read_key() -> str:
    p = key_file()
    try:
        key = p.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise PoolAuthError(f"cannot read the pool key file {p} ({type(e).__name__}); copy friday's ~/.config/model-accounts/mcp.key here (0600)") from None
    if not key:
        raise PoolAuthError(f"pool key file {p} is empty")
    return key


# ---------------------------------------------------------------- transport

def _urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # address comes from registry / env, not user input
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
        raise PoolUnreachable(f"cannot reach the account pool {url}: {type(e).__name__}") from None


def _decode_body(text: str) -> dict:
    """Response body → JSON-RPC envelope (SSE `data:` lines accepted)."""
    s = text.strip()
    if s.startswith("event:") or s.startswith("data:"):
        datas = [ln[5:].strip() for ln in s.splitlines() if ln.startswith("data:")]
        s = datas[-1] if datas else ""
    try:
        env = json.loads(s)
    except ValueError:
        raise PoolUnreachable("the pool returned unreadable content (not JSON)") from None
    if not isinstance(env, dict):
        raise PoolUnreachable("the pool returned unreadable content (not an object)")
    return env


def _rpc(method: str, params: dict, *, name: str = "", transport: Transport | None = None, timeout: float = TIMEOUT_S) -> dict:
    url = endpoint()
    key = _read_key()
    body_params = dict(params)
    body_params["_meta"] = {"io.modelcontextprotocol/protocolVersion": PROTOCOL, "io.modelcontextprotocol/clientCapabilities": {}}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": body_params}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": "Bearer " + key, "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    if name:
        headers["Mcp-Name"] = name
    status, text = (transport or _urllib_transport)(url, headers, body, timeout)
    if status in (401, 403):
        raise PoolAuthError(f"the pool rejected the key (HTTP {status})")
    if status >= 500:
        raise PoolUnreachable(f"account pool HTTP {status}")
    if status >= 400:
        raise PoolToolError(name or method, f"HTTP {status}: {text[:200]}")
    return _decode_body(text)


def _unwrap(tool: str, env: dict) -> Any:
    if env.get("error"):
        raise PoolToolError(tool, env["error"])
    result = env.get("result")
    if not isinstance(result, dict):
        raise PoolToolError(tool, "no result")
    payload: Any = result.get("structuredContent")
    if payload is None:
        content = result.get("content")
        if content is not None and not isinstance(content, list):
            raise PoolToolError(tool, "response content is not a list")
        texts = [c.get("text") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
        if not all(isinstance(t, str) for t in texts):
            raise PoolToolError(tool, "response content.text is not a string")
        raw = "\n".join(texts)
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
    if result.get("isError"):
        raise PoolToolError(tool, payload)
    return payload


def call(tool: str, args: Mapping[str, Any] | None = None, *, wait_s: float = 0.0, transport: Transport | None = None,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic, timeout: float = TIMEOUT_S) -> Any:
    """Call one pool tool and return the JSON it gives (parsed dict / list).

    Unreachable: `wait_s<=0` raises PoolUnreachable; `wait_s>0` backs off doubling from 30 s (cap 10 min) until the total wait is used up, then raises the last PoolUnreachable.
    Only "unreachable" is retried; auth / tool errors raise at once. Parameters whose value is None are not sent."""
    clean = {k: v for k, v in (args or {}).items() if v is not None}
    deadline = clock() + max(0.0, wait_s)
    delay = BACKOFF_START_S
    while True:
        try:
            env = _rpc("tools/call", {"name": tool, "arguments": clean}, name=tool, transport=transport, timeout=timeout)
            return _unwrap(tool, env)
        except PoolUnreachable:
            left = deadline - clock()
            if left <= 0:
                raise
            sleep(min(delay, left))
            delay = min(delay * 2, BACKOFF_CAP_S)


def tools_list(*, transport: Transport | None = None) -> list[dict]:
    """Fetch the tool list live (name + inputSchema); ⛔ do not cache it as code."""
    env = _rpc("tools/list", {}, transport=transport)
    if env.get("error"):
        raise PoolToolError("tools/list", env["error"])
    return list((env.get("result") or {}).get("tools") or [])


# ---------------------------------------------------------------- spool queue (when release / report cannot be sent)

def spool_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "pool-spool.jsonl"


class _SpoolLock:
    """File lock of the spool queue: several processes (dispatch / relay / dev sessions) picking at once all flush, so read-modify-write must be exclusive, or items are resent or a line another just appended is lost."""

    def __enter__(self):
        p = spool_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(p) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def _spool_append(lines: list[str]) -> None:
    p = spool_path()
    with _SpoolLock():
        with p.open("a", encoding="utf-8") as fh:
            fh.write("".join(ln.rstrip("\n") + "\n" for ln in lines))
        os.chmod(p, 0o600)


def send_or_spool(tool: str, args: Mapping[str, Any], **kw: Any) -> dict:
    """Write calls (finish_ticket / flow_report …): sent → `{"sent": True, "result": …}`;
    pool unreachable → spooled `{"sent": False, "spooled": True}` (`flush_spool` once connected). Auth / tool errors still raise."""
    try:
        return {"sent": True, "result": call(tool, args, **kw)}
    except PoolUnreachable:
        _spool_append([json.dumps({"tool": tool, "args": dict(args), "at": time.time()}, ensure_ascii=False)])
        return {"sent": False, "spooled": True}


#: a claim file with **no heartbeat** for longer than this (mtime not renewed) = its process died; the next flush merges it back.
#: While claimed, flush rewrites the claim file after each send and a background thread touches it every `CLAIM_STALE_S / 4` s, so one slow call is not taken for a dead process.
CLAIM_STALE_S = 600.0


def _read_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _atomic_write(path: Path, lines: list[str]) -> None:
    """Temp file + rename: a process exit / full disk mid-write does not truncate the original."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)                    # a leftover temp file of the same name may have wider permissions: delete and recreate
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)      # 0600 from the start, no umask-readable window
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(ln + "\n" for ln in lines))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)                # on write / rename failure leave no temp copy with queue content
        raise


def _rewrite_claim(claimed: Path, rest: list[str]) -> None:
    """The claim file keeps only unprocessed lines; also refreshes mtime = heartbeat."""
    _atomic_write(claimed, rest)


class _Heartbeat:
    """Touch the claim file periodically while claimed, so slow calls (wait_s backoff etc.) are not merged back by another process as dead."""

    def __init__(self, path: Path):
        self.path, self._stop = path, threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(CLAIM_STALE_S / 4):
            try:
                os.utime(self.path)
            except OSError:
                pass

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()


def _requeue(claimed: Path) -> None:
    """Merge the claim file's unprocessed lines back to the head of the queue and delete it (inside the lock; an unreadable claim file = already merged, do nothing)."""
    with _SpoolLock():
        try:
            rest = _read_lines(claimed)
        except OSError:
            return
        if rest:
            try:
                cur = _read_lines(spool_path())
            except FileNotFoundError:
                cur = []                                 # other OSErrors (permissions etc.) propagate: keep the claim file, ⛔ never replace the original with an empty queue
            _atomic_write(spool_path(), rest + cur)      # atomic replace: exiting mid-write does not truncate lines other processes just appended
        claimed.unlink(missing_ok=True)


def _advance(claimed: Path, rest: list[str]) -> None:
    """This line is done: the claim file keeps only `rest`. Takeover also happens inside the lock, so here we either see the file or see it merged away, ⛔ never recreate one already taken over."""
    with _SpoolLock():
        if claimed.exists():
            _rewrite_claim(claimed, rest)


def flush_spool(**kw: Any) -> dict:
    """Resend the spool in order; entries the pool explicitly rejects (`PoolToolError` / bad line) are dropped and counted in `dropped` (replaying will not help).
    Pool unreachable or another `PoolError` (key rejected / no address) = this one was not sent and later ones cannot be: stop, merge the unsent back to the head
    (stops other than "unreachable" return `error`=exception class name, no raise); unexpected non-PoolError exceptions also merge back before raising, ⛔ no claim file left.
    Multi-process safe: first **claim** the whole queue inside the lock (rename to a unique `.claimed-<pid>-<random>`, ⛔ never overwrite another's), resend outside the lock;
    each sent / dropped line is removed from the claim file (after a crash only unprocessed lines are merged back, nothing sent is resent); a claim file with no heartbeat for `CLAIM_STALE_S` counts as a dead process and the next flush merges it."""
    p = spool_path()
    claimed = p.with_name(f"{p.name}.claimed-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    lines: list[str] = []
    with _SpoolLock():
        taken: list[Path] = []
        for stale in p.parent.glob(f"{p.name}.claimed-*"):
            try:
                if not stale.name.endswith(".tmp") and time.time() - stale.stat().st_mtime > CLAIM_STALE_S:
                    lines += _read_lines(stale)
                    taken.append(stale)
            except OSError:
                continue
        try:
            lines += _read_lines(p)
            taken.append(p)
        except OSError:
            pass
        if lines:
            _rewrite_claim(claimed, lines)        # write the new claim file before deleting the old: a crash in between duplicates at worst, loses nothing
        for f in taken:
            f.unlink(missing_ok=True)
    if not lines:
        return {"sent": 0, "left": 0, "dropped": 0}
    sent = dropped = 0
    left = 0
    error = ""
    try:
        with _Heartbeat(claimed):
            for i, ln in enumerate(lines):
                if not claimed.exists():     # paused too long and taken over as dead by another process: the rest is theirs, ⛔ no resend / recreate
                    left = len(lines) - i
                    error = "ClaimLost"
                    break
                try:
                    item = json.loads(ln)
                    tool, args = item["tool"], item.get("args")
                    args = {} if args is None else args
                    if not isinstance(tool, str) or not isinstance(args, dict):
                        raise ValueError("bad line")
                    json.dumps(args, ensure_ascii=False).encode("utf-8")      # unsendable lines (unpaired surrogates etc.): drop as bad, ⛔ do not let them block the head
                except (ValueError, KeyError, TypeError, AttributeError):
                    dropped += 1                  # only bad lines (parse / key lookup failure) are dropped; unexpected errors in call() merge back via finally
                    _advance(claimed, lines[i + 1:])
                    continue
                try:
                    call(tool, args, **kw)
                    sent += 1
                except PoolToolError:
                    dropped += 1
                except PoolError as e:
                    left = len(lines) - i
                    if not isinstance(e, PoolUnreachable):
                        error = type(e).__name__
                    break
                _advance(claimed, lines[i + 1:])
    finally:
        _requeue(claimed)
    out = {"sent": sent, "left": left, "dropped": dropped}
    if error:
        out["error"] = error
    return out


# ---------------------------------------------------------------- thin wrappers (what callers need now; add new tools here)

def board(**kw: Any) -> dict:
    """Quota board `{generated_at, collectors, accounts}` (= in-process `quotaboard.load`; `pool_status family=board`). Pool unreadable → raises."""
    out = call("pool_status", {"family": "board"}, **kw)
    b = out.get("board") if isinstance(out, dict) else None
    if not isinstance(b, dict):
        raise PoolToolError("pool_status", "no board in the response")
    return b


def account_list(family: str | None = None, **kw: Any) -> list[dict]:
    """Account list (registry order; `usable` / `enabled` / `retire` / `login`). family: claude / codex / agy …, default all."""
    out = call("account_list", {"family": family}, **kw)
    res = out.get("result") if isinstance(out, dict) else None
    accounts = (res or {}).get("accounts") if isinstance(res, dict) else None
    if not isinstance(accounts, list):
        raise PoolToolError("account_list", "no accounts in the response")
    return [a for a in accounts if isinstance(a, dict)]


def usage_read(family: str | None = None, accounts: list[str] | None = None, **kw: Any) -> dict:
    """Per account: 5h / 7d usage, reset times, reading freshness, plan, reserve line, credit + one `line` (`usage_read`).
    Returns `{generated_at, accounts:[{account, family, plan, windows{5h,7d,…}, limits, reserve, credit, line}], credit_note}`.
    Callers ⛔ must not read local credentials / call official usage APIs; pool unreadable → raises."""
    out = call("usage_read", {"family": family, "accounts": accounts}, **kw)
    res = out.get("result") if isinstance(out, dict) else None
    if not isinstance(res, dict) or not isinstance(res.get("accounts"), list):
        raise PoolToolError("usage_read", "no accounts in the response")
    return res


def usage_report(machine: str, rate_limits: Mapping[str, Any], *, login_email: str | None = None,
                 token_fp: str | None = None, api_key_session: bool | None = None, **kw: Any) -> dict:
    """Report another machine's Claude Code statusline `rate_limits` (`{five_hour|seven_day: {used_percentage, resets_at}}`) to the pool (`usage_report`).
    Unrecognized account (email / fingerprint matches no registered one) = `recorded: 0` (no raise); token_fp is only the first 16 chars of sha256, ⛔ never the token. A write: the caller decides to drop / retry."""
    out = call("usage_report", {"machine": machine, "rate_limits": dict(rate_limits), "login_email": login_email,
                                "token_fp": token_fp, "api_key_session": api_key_session}, **kw)
    if isinstance(out, dict) and "recorded" not in out and isinstance(out.get("result"), dict):
        out = out["result"]              # accept the {rc, result:{…}} envelope (the recorded "unrecognized" response is flat)
    return out if isinstance(out, dict) else {"recorded": 0, "why": "pool response is not an object"}


#: short cache of "does this family have a non-disabled account now" (asked by runner.active_chain / engine selection every time): the pool decides, Gideon only caches tens of seconds;
#: unreachable is also cached briefly (cannot tell = None), ⛔ never ask live on every model call site
USABLE_TTL_S = 60.0
USABLE_DOWN_TTL_S = 120.0
#: families whose full disablement makes the chain skip the tier (Claude; codex also has a paid-key slot, disabling main accounts only filters credential rows, not the tier)
SUBSCRIPTION_FAMILIES = ("claude",)
_USABLE_MEMO: dict[str, tuple[float, frozenset[str] | None]] = {}


def _retired_now(row: Mapping[str, Any], now: float) -> bool:
    """Does the pool consider this row disabled: `enabled` false, or a scheduled retirement whose time has come (unparseable `retire.at` → look at `usable`).
    ⛔ Do not treat "credential temporarily unusable / needs re-login" (`usable` false but no retirement) as disabled: that waits for a login, the family is not offline."""
    if row.get("enabled") is False:
        return True
    r = row.get("retire")
    if not r:
        return False
    at = r.get("at") if isinstance(r, Mapping) else None
    if isinstance(at, str):
        try:
            return datetime.fromisoformat(at).timestamp() <= now
        except ValueError:
            pass
    return not row.get("usable")


def usable_names(family: str, **kw: Any) -> frozenset[str] | None:
    """Names of accounts not disabled right now (`account_list` without `enabled=false`, no retirement or time not yet reached; temporarily unusable credentials **still count**,
    that is waiting for login, not offline); unreachable / bad response / no accounts of this family → None = **cannot tell** (callers treat as "no information",
    ⛔ not as family disabled, still less ⛔ fall back to a local disable table). Which account is retired when is the pool's call (`registry_set_retire`); Gideon records no retirement dates."""
    now = _clock()
    hit = _USABLE_MEMO.get(family)
    if hit is not None and now < hit[0]:
        return hit[1]
    try:
        rows = account_list(family, **kw)
    except (PoolError, OSError, ValueError, http.client.HTTPException):
        names, ttl = None, USABLE_DOWN_TTL_S
    else:
        mine = [r for r in rows if str(r.get("family") or family) == family and r.get("name")]
        wall = time.time()                                 # retirement time is wall clock; the cache uses monotonic
        names = frozenset(str(r["name"]) for r in mine if not _retired_now(r, wall)) if mine else None
        ttl = USABLE_TTL_S
    _USABLE_MEMO[family] = (now + ttl, names)
    return names


def family_usable(family: str, **kw: Any) -> bool | None:
    """Does this family (claude / codex) still have a non-disabled account: True / False (whole family disabled); pool cannot tell → None (caller proceeds, account selection reports it)."""
    names = usable_names(family, **kw)
    return None if names is None else bool(names)


def keep_usable(family: str, rows: Mapping[str, Any], **kw: Any) -> dict:
    """Credential rows `{account: row}` minus accounts the pool considers unusable (disabled / retirement reached); pool cannot tell → unchanged (⛔ no local-table fallback)."""
    names = usable_names(family, **kw)
    return dict(rows or {}) if names is None else {n: r for n, r in (rows or {}).items() if n in names}


def order_show(orders: Mapping[str, Any], site: str, category: str = "", **kw: Any) -> list[str] | None:
    """Model order for a call site in an inline definition, resolved / validated / normalized by the pool (`order_show`; owner shorthand such as `opus 5.6 high` is accepted) → text chain
    `["claude-opus-5-6 high", …]`; not defined (rc 78) → None. Unrecognized syntax: pool errors → `PoolToolError`; unreachable → `PoolUnreachable`."""
    out = call("order_show", {"orders": dict(orders), "site": site, "category": category or None}, **kw)
    if not isinstance(out, dict):
        raise PoolToolError("order_show", "response is not an object")
    res = out.get("result")
    chain = res.get("chain") if isinstance(res, dict) else None
    if out.get("rc") == 78:
        return None                                                  # not defined (the caller asks the owner)
    if out.get("rc") not in (0, None):
        raise PoolToolError("order_show", f"the pool returned rc={out.get('rc')}: {str(res)[:120]}")
    if chain is None:
        raise PoolToolError("order_show", "response has rc=0 but no chain")      # only rc 78 means undefined; do not take an incomplete response as undefined and bother the owner
    if not isinstance(chain, list) or not all(isinstance(x, str) for x in chain):
        raise PoolToolError("order_show", "chain in the response is not a list of strings")
    return list(chain)


def pick_family(args: Mapping[str, Any], **kw: Any) -> dict:
    """Pick one currently usable account within codex / agy (`pick_family`). Returns the full envelope `{rc, result, env_file, remote}`
    (rc 75 = none usable, result.until is the earliest time, no raise); the envelope holds credential locations, ⛔ do not log it whole. Parsing and env loading are in `poolcodex`."""
    out = call("pick_family", args, **kw)
    return out if isinstance(out, dict) else {"rc": 1, "result": {}, "raw": out}


def report_outcome(args: Mapping[str, Any], **kw: Any) -> dict:
    """Report an account's run outcome (`report_outcome`: ok / limited / auth_failed; limited cools down until the recovery time the pool read, `until` optional).
    If it cannot be sent (pool unreachable) it is spooled, ⛔ raises; returns `send_or_spool`'s `{sent, ...}`."""
    return send_or_spool("report_outcome", args, **kw)


def account_env(family: str, name: str, **kw: Any) -> dict:
    """Account name → config dir / env / login state (`account_env`; credential files are delivered to each machine by the pool, ⛔ callers never write auth.json / tokens).
    Returns the full envelope (env loading: `poolflow.load_env`)."""
    out = call("account_env", {"family": family, "name": name}, **kw)
    return out if isinstance(out, dict) else {"rc": 1, "result": {}, "raw": out}


def pool_info(**kw: Any) -> dict:
    out = call("pool_info", {}, **kw)
    return out if isinstance(out, dict) else {"raw": out}


def flow_start(args: Mapping[str, Any], **kw: Any) -> dict:
    """Start a ticket lifecycle (`flow_start`: pick an account and the pool remembers it; on rate limit switch with `flow_report`).
    Returns the full envelope `{rc, result, env_file, remote}` (rc 75 = whole chain has no account, 78 order undefined … all in the envelope, no raise); it holds credential locations, ⛔ do not log it whole.
    Parsing and env loading are in `poolflow`."""
    out = call("flow_start", args, **kw)
    return out if isinstance(out, dict) else {"rc": 1, "result": {}, "raw": out}


def flow_report(args: Mapping[str, Any], **kw: Any) -> dict:
    """Report the outcome of the ticket a flow holds (`flow_report`: rate limit / auth failure → the pool cools that account, switches and returns a new ticket; ok / failed closes). Envelope as `flow_start`."""
    out = call("flow_report", args, **kw)
    return out if isinstance(out, dict) else {"rc": 1, "result": {}, "raw": out}


def flow_show(flow: str, **kw: Any) -> dict:
    """Read-only look at which step a flow is on (recover the ticket in hand after a lost response)."""
    out = call("flow_show", {"flow": flow}, **kw)
    return out if isinstance(out, dict) else {"rc": 1, "result": {}, "raw": out}


# ---------------------------------------------------------------- failure / rate-limit judgement: criteria live only in the pool, Gideon keeps no word list

UNKNOWN = "unknown"
JUDGE_TIMEOUT_S = 12.0
JUDGE_MAX_CHARS = 16_000
#: pool `classify_text.kind` (`rate_limited` / `quota_exhausted` / `org_restricted` / `auth_failed` / `overloaded`) → Gideon's account fault classes:
#: limited = wait until release or switch; auth = needs a human (re-login / org settings / top up), waiting just spins; transient = overload / Cloudflare, not the account.
_KIND_FAULT = {"rate_limited": "limited", "quota_exhausted": "auth", "auth_failed": "auth", "overloaded": "transient"}


class Verdict:
    """Result of one judgement. `fault` ∈ limited / auth / transient / "" (pool does not recognize it = not an account problem) / unknown (pool unreachable, cannot judge)."""
    __slots__ = ("fault", "kind", "resets_at", "fix", "tool_429", "failure_kind", "why", "cloudflare", "lines", "rate_limits")

    def __init__(self, fault: str = "", kind: str = "", resets_at: float | None = None, fix: str = "",
                 tool_429: bool = False, failure_kind: str = "", why: str = "", cloudflare: bool = False,
                 lines: tuple[str, ...] = (), rate_limits: dict | None = None):
        self.fault, self.kind, self.resets_at, self.fix = fault, kind, resets_at, fix
        self.tool_429, self.failure_kind, self.why = tool_429, failure_kind, why
        self.rate_limits = rate_limits            # family=codex with token_count events in the text: windows parsed by the pool {state, resets_at, windows[...]}
        self.lines = lines                        # matched lines the pool recognized (masked), for position checks like "the whole thing is a banner"
        self.cloudflare = cloudflare              # pool v0.23: Cloudflare block page (kind is still overloaded, distinct from 529)

    @property
    def unknown(self) -> bool:
        return self.fault == UNKNOWN

    def __repr__(self) -> str:  # pragma: no cover - debugging
        return f"Verdict({self.fault!r}, kind={self.kind!r}, resets_at={self.resets_at!r})"


def _unknown(why: str) -> Verdict:
    return Verdict(fault=UNKNOWN, why=why[:200])


def _breaker_open() -> bool:
    return _clock() < _down_until


def _trip() -> None:
    """Pool unreachable: trip a breaker, longer with each consecutive failure (20 → 40 → 80 → cap 120 s). relay polls every 60 s,
    a fixed 20 s breaker would be open again each beat and every beat would hit the 12 s timeout; cap > one beat, so most beats skip the network while the pool is down."""
    global _down_until, _down_n
    with _LOCK:
        if _clock() < _down_until:                            # already tripped (a concurrent in-flight call failing later): no doubling, no extension
            return
        if _clock() > _down_until + 2 * DOWN_HOLD_MAX_S:      # last trip is long past: the consecutive count does not carry over
            _down_n = 0
        _down_until = _clock() + min(DOWN_HOLD_S * (2 ** _down_n), DOWN_HOLD_MAX_S)
        _down_n = min(_down_n + 1, 8)


def _recovered() -> None:
    """A judgement call got a pool response (whatever the verdict): reset the breaker's consecutive failure count."""
    global _down_n
    with _LOCK:
        _down_n = 0


#: do not ask the pool repeatedly about the same failure text in a short time (account_fault + plain_ask, classify + re-check ask the same); cache only verdicts the pool gave, ⛔ never unknown
MEMO_TTL_S = 60.0
MEMO_MAX = 64
_MEMO: dict[tuple, tuple[float, Verdict]] = {}
_LOCK = threading.Lock()
#: breaker after a judgement call cannot reach the pool: return unknown without network for this period (relay every beat / dispatch several judgements in a row would each hang on the 12 s timeout)
DOWN_HOLD_S = 20.0
DOWN_HOLD_MAX_S = 120.0
_down_until = 0.0
_down_n = 0
_clock = time.monotonic
#: judgement calls must not raise into callers (relay / dispatch loops have no try): any pool channel exception collapses to unknown
#: TypeError / AttributeError = a malformed pool response slipping past _unwrap
#: already judged "one failed round → session state": rate-limit sleeps can last dozens of hours and relay rereads the same failure text every 60 s; asking the pool each beat (judge_agy + judge_text
#: with resets_at, which MEMO does not cache) would multiply network calls hundreds of times. The key includes the round's anchor (end time / uuid), so a new failed round has a new key and ⛔ never reuses an old release time
SETTLED_MAX = 64
_SETTLED: dict[str, Any] = {}


def settled(key: tuple, compute: Callable[[], Any], keep: Callable[[Any], bool]) -> Any:
    """Compute once per `key` (`compute` asks the pool); if `keep(result)` is false (the pool gave no verdict = unknown) do not cache, judge again next beat."""
    k = hashlib.sha1(repr(key).encode("utf-8", "replace")).hexdigest()
    with _LOCK:
        if k in _SETTLED:
            _SETTLED[k] = val = _SETTLED.pop(k)               # a hit moves to newest: a sleeping rate-limit entry is not evicted by newcomers
            return val
    val = compute()
    if keep(val):
        with _LOCK:
            while len(_SETTLED) >= SETTLED_MAX:
                _SETTLED.pop(next(iter(_SETTLED)), None)
            _SETTLED[k] = val
    return val


_JUDGE_ERRORS = (PoolError, OSError, ValueError, http.client.HTTPException, TypeError, AttributeError)


def _hit_lines(lines: Any) -> tuple[str, ...]:
    if not isinstance(lines, dict):
        return ()
    return tuple(str(x) for v in lines.values() if isinstance(v, list) for x in v if isinstance(x, str))


def judge_text(text: str | None, family: str, scope: str = "tail", *, org_as: str = "auth", tz: str = "",
               now: float | None = None, **kw: Any) -> Verdict:
    """Failure text → the pool's full-text verdict (`classify_text`). ⛔ No local word list; pool unreachable / auth / tool error → `Verdict(fault="unknown")`
    (the caller escalates in runner / treats as cannot judge), ⛔ no local fallback. `org_as`: whether org restrictions (the owner must change platform settings) count as auth or limited.
    `tz` / `now`: timezone name / reference time (epoch s) used to read the release time when scope=banner (a banner naming no zone is read in tz).
    Empty text is not sent to the pool (no failure text = no fault)."""
    s = (text or "").strip()
    if not s:
        return Verdict()
    kw.setdefault("timeout", JUDGE_TIMEOUT_S)
    mk = (s[-JUDGE_MAX_CHARS:], family, scope, org_as, tz, now)
    with _LOCK:
        hit = _MEMO.get(mk)
    if hit and _clock() - hit[0] < MEMO_TTL_S:
        return hit[1]
    if _breaker_open():
        return _unknown("pool just unreachable, breaker open")
    try:
        args = {"text": mk[0], "family": family, "scope": scope}
        if tz:
            args["tz"] = tz
        if now is not None:
            args["now"] = now
        out = call("classify_text", args, **kw)
    except _JUDGE_ERRORS as e:
        _trip()
        return _unknown(type(e).__name__)
    _recovered()
    res = out.get("result") if isinstance(out, dict) else None
    if not isinstance(res, dict):
        return _unknown("no result in the pool response")
    kind = str(res.get("kind") or "")
    fault = org_as if kind == "org_restricted" else _KIND_FAULT.get(kind, "")
    ra = res.get("resets_at")
    v = Verdict(fault=fault, kind=kind, resets_at=float(ra) if isinstance(ra, (int, float)) and not isinstance(ra, bool) else None,
                fix=str(res.get("fix") or ""), tool_429=bool(res.get("tool_429")),
                cloudflare=res.get("cloudflare") is True, lines=_hit_lines(res.get("lines")),
                rate_limits=res.get("rate_limits") if isinstance(res.get("rate_limits"), dict) else None)
    if v.resets_at is None:                 # verdicts with a release time are not cached: an absolute time in the cache goes stale
        with _LOCK:
            while len(_MEMO) >= MEMO_MAX:
                _MEMO.pop(next(iter(_MEMO)), None)
            _MEMO[mk] = (_clock(), v)
    return v


def judge_agy(stdout: str, stderr: str, rc: int, **kw: Any) -> Verdict:
    """One agy call → the pool's full structured parse (`classify_output family=agy`): `failure_kind` ∈ quota_exhausted / auth_failed / tool_429 / ….
    Unreachable as in `judge_text`."""
    kw.setdefault("timeout", JUDGE_TIMEOUT_S)
    if _breaker_open():
        return _unknown("pool just unreachable, breaker open")
    args = {"family": "agy", "output_text": (stdout or "")[-JUDGE_MAX_CHARS:], "stderr": (stderr or "")[-JUDGE_MAX_CHARS:], "rc": int(rc)}
    try:
        out = call("classify_output", args, **kw)
    except _JUDGE_ERRORS as e:
        _trip()
        return _unknown(type(e).__name__)
    _recovered()
    res = out.get("result") if isinstance(out, dict) else None
    if not isinstance(res, dict):
        return _unknown("no result in the pool response")
    fk = str(res.get("failure_kind") or "")
    fault = {"quota_exhausted": "limited", "auth_failed": "auth"}.get(fk, "")
    return Verdict(fault=fault, kind=fk, tool_429=(fk == "tool_429"), failure_kind=fk)


# ---------------------------------------------------------------- Claude session transcript judgement: the state machine lives only in the pool

TRANSCRIPT_MAX_BYTES = 250_000          # pool `transcript_text` limit is 256 KiB (errors beyond): callers pass the tail only


class TranscriptState:
    """`session` from pool `classify_output`: `state` ∈ active / ended / limited / transient / auth / fatal / empty,
    or `unknown` (pool unreachable / bad response, cannot judge; ⛔ no local fallback). All times are epoch seconds."""
    __slots__ = ("state", "at", "resets_at", "limit_type", "detail", "uuid", "cloudflare", "why")

    def __init__(self, state: str, at: float | None = None, resets_at: float | None = None, limit_type: str = "",
                 detail: str = "", uuid: str = "", cloudflare: bool = False, why: str = ""):
        self.state, self.at, self.resets_at, self.limit_type = state, at, resets_at, limit_type
        self.detail, self.uuid, self.cloudflare, self.why = detail, uuid, cloudflare, why

    @property
    def unknown(self) -> bool:
        return self.state == UNKNOWN


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def judge_transcript(*, text: str | None = None, record: Mapping[str, Any] | str | None = None, tz: str = "",
                     now: float | None = None, **kw: Any) -> TranscriptState:
    """Session transcript (raw JSONL tail `text`, or a single conversation record `record`) → the pool judges session state (`classify_output family=claude`).
    Criteria (isSidechain / take the last conversation record / structured resetsAt before banner / Cloudflare) are all in the pool, ⛔ no local copy;
    unreachable / auth / tool error / malformed response → `TranscriptState("unknown")`, no raise (the relay loop has no try). An empty transcript is not sent → `empty`."""
    if (text is None) == (record is None):
        raise ValueError("pass exactly one of text and record")
    if text is not None and not text.strip():
        return TranscriptState("empty")
    kw.setdefault("timeout", JUDGE_TIMEOUT_S)
    if _breaker_open():
        return TranscriptState(UNKNOWN, why="pool just unreachable, breaker open")
    args: dict[str, Any] = {"family": "claude"}
    if tz:
        args["tz"] = tz
    if now is not None:
        args["now"] = now
    if text is not None:
        args["transcript_text"] = text
    else:
        args["transcript_record"] = record
    try:
        out = call("classify_output", args, **kw)
    except _JUDGE_ERRORS as e:
        if isinstance(e, PoolUnreachable):
            _trip()
        return TranscriptState(UNKNOWN, why=type(e).__name__)
    res = out.get("result") if isinstance(out, dict) else None
    ss = res.get("session") if isinstance(res, dict) else None
    if not isinstance(ss, dict) or not isinstance(ss.get("state"), str) or not ss["state"]:
        return TranscriptState(UNKNOWN, why="no session in the pool response")
    return TranscriptState(ss["state"], at=_num(ss.get("at")), resets_at=_num(ss.get("resets_at")),
                           limit_type=str(ss.get("limit_type") or ""), detail=str(ss.get("detail") or ""),
                           uuid=str(ss.get("uuid") or ""), cloudflare=ss.get("cloudflare") is True)
