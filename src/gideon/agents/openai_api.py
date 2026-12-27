# -*- coding: utf-8 -*-
"""openai_api tier: calls the OpenAI Responses API directly, spending the API credit that came with the subscription (design: docs/design/openai-api.md).

Gifted credit pays only API platform usage, not Codex usage through an API key, hence a separate tier. All criteria are in code:
- **Only work without tools** (`tools == "none"`: chat / summary / judgement / correction / review); code writing, repo reading, device operation are recorded skipped.
- **Only on the pool's machine (friday)**: key values never leave friday (safety.secrets-stay-on-host); other machines don't queue this tier at all.
- **Gifted money only**: the codex-family keys in the pool's `credit_list` have usable (not expired, estimable) gifted lots that stay above the safety margin after locally recorded direct-call spend.
  Pool unreadable / balance inestimable / model without price = skip this tier, continue the normal chain.
- The pool gives the key (avoid all subscription accounts so `pick_family` lands on the paid slot), held only in process memory for the header; quota / bad-key judgement goes to the pool's `classify_text`,
  reported back with `report_outcome` (the pool cools that key).
"""
from __future__ import annotations

import base64
import fcntl
import http.client
import json
import logging
import mimetypes
import os
import pwd
import queue
import threading
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import poolclient as PC
from . import poolcodex as CX
from . import poolflow as PF
from .base import AgentTask, Attempt
from .creds import scrub

LOG = logging.getLogger(__name__)

NAME = "openai_api"
URL = "https://api.openai.com/v1/responses"
#: which whole chains (`modelprefs.Chain` tiers) put this tier first; code review (fixed order, reads the repo) and dispatch / investigation sessions don't
LEVELS = ("default", "cloud", "review", "doctor")
#: the pool is only on this machine (the key only enters memory here)
HOST = "friday"
#: cache of the pool's credit reading (`active_chain` asks every time): no re-asking within tens of seconds
CACHE_S = 60.0
POOL_TIMEOUT_S = 6.0
CALLER = CX.CALLER_PREFIX + NAME
SPEND_NAME = "openai-api-spend.jsonl"
#: the billing page lags real usage: direct-call spend this long before the reading time is still deducted (over-deduct rather than under)
BILLING_LAG_S = 3600.0
#: input tokens outside the body text (message wrapping etc.), added to the worst-case estimate
OVERHEAD_TOKENS = 1000
#: when the pool gives a key without gifted credit, avoid it and ask again until no new one; this is a hard cap against loops
PICK_MAX = 20
#: lower bound of `image_tokens`: a `detail: high` image is at most 2500 patches (OpenAI image pricing page), ≤2.5 tokens each
MIN_IMAGE_TOKENS = 6250
#: after picking etc., if less than this many seconds remain for the order, don't send (it would likely be wasted)
MIN_POST_S = 5.0


@dataclass(frozen=True)
class Conf:
    max_output_tokens: int
    image_tokens: int
    prices: dict = field(default_factory=dict)        # model → (input, output) USD per million tokens

    def cost(self, model: str, input_tokens: float, output_tokens: float) -> float | None:
        """Estimated price (USD); no price for the model → None."""
        p = self.prices.get(model)
        return None if p is None else (input_tokens * p[0] + output_tokens * p[1]) / 1e6


def conf_path() -> Path:
    from ..config import REPO_ROOT
    return REPO_ROOT / "config" / "openai_api.toml"


def load_conf(path: Path | None = None) -> Conf | None:
    """Unreadable / wrong / `enabled` not true → None (whole tier unused; WARNING when wrong; ⛔ making every model call raise)."""
    f = path or conf_path()
    try:
        d = tomllib.loads(f.read_text(encoding="utf-8"))
        if d.get("enabled") is not True:
            return None
        prices = {str(m): (float(v["input"]), float(v["output"])) for m, v in (d.get("price") or {}).items()}
        out, img = int(d["max_output_tokens"]), int(d["image_tokens"])
        if out <= 0 or img < MIN_IMAGE_TOKENS or any(a <= 0 or b <= 0 for a, b in prices.values()):
            raise ValueError(f"values must be greater than 0, image_tokens at least {MIN_IMAGE_TOKENS}")
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError, AttributeError) as e:
        LOG.warning("can't read openai_api config (%s), tier unused: %s: %s", f, type(e).__name__, str(e)[:120])
        return None
    return Conf(out, img, prices)


# ---------------------------------------------------------------- local direct-call spend (the pool doesn't see direct calls; bridges billing readings)

def ledger_dir() -> Path:
    """The ledger is fixed under this user's home, ⛔ following `GIDEON_STATE_DIR` / `XDG_STATE_HOME` / `HOME`: a process with another state dir (isolated live test)
    keeping its own would spend the same balance again alongside the everyday process."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "gideon" / "agents"


def spend_path() -> Path:
    d = ledger_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d / SPEND_NAME


def record_spend(row: dict) -> None:
    """Append a row (same `id` written later overrides: pre-record the worst cost, correct to actual after the reply). Only account id, model, token counts and cost, ⛔ content.
    Durable on return (the pre-record must hit disk before the request: if power drops after acceptance, the entry must survive); raises OSError if not."""
    path = spend_path()
    with path.open("a+b") as fh:                     # closing releases the lock; lock the ledger itself (⛔ `.lock`: already held during pre-record)
        fcntl.flock(fh, fcntl.LOCK_EX)
        end = fh.seek(0, os.SEEK_END)
        if end:                  # a previous write was killed halfway leaving a partial line: add a newline first, ⛔ losing this row with it
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    if not end:                                      # new ledger: persist the directory entry too
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def spent_since(since: float) -> float:
    """Total estimated direct-call spend since `since` (billing reading time minus `BILLING_LAG_S`), **across all keys**: two keys of one org
    may register the same gifted lot, separate deduction would spend it twice (rather under-spend). No ledger = 0; unreadable raises OSError (caller: inestimable)."""
    try:
        lines = spend_path().read_text(encoding="utf-8", errors="replace").split("\n")     # ⛔ splitlines: U+2028 would split rows
    except FileNotFoundError:
        return 0.0
    rows: dict[str, dict] = {}
    for ln in lines:
        try:
            r = json.loads(ln)
            rows[str(r["id"])] = r
        except (ValueError, KeyError, TypeError):
            continue
    return sum(float(r.get("cost") or 0) for r in rows.values() if float(r.get("at") or 0) >= since - BILLING_LAG_S)


# ---------------------------------------------------------------- remaining gifted credit (source of truth: pool credit_list)

@dataclass(frozen=True)
class Gift:
    account: str             # account id (codex-api:<account>)
    remaining: float         # pool's estimated gifted balance − local direct-call spend (USD, all keys deducted)
    margin: float            # total safety margin given by the pool
    expires_at: float        # earliest-expiring lot (no expiry = inf)
    pool_left: float         # pool's estimated gifted balance (local spend not deducted)
    since: float             # earliest billing reading time: deduct local spend from here


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _at(v) -> float | None:
    """Pool time field: epoch seconds or ISO string."""
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v).timestamp()
        except ValueError:
            return None
    return _num(v)


def view(keys: list, now: float, spent: Callable[[float], float]) -> list[Gift]:
    """pool `credit_list` keys → keys whose gifted credit can still be spent (soonest-expiring first). Only codex-family (OpenAI), gift, pool says usable and
    estimable, not expired, with balance and time reported; above the safety margin after local spend. Pure function."""
    out = []
    for key in keys or []:
        account = str(key.get("account") or "") if isinstance(key, dict) else ""
        if not account.startswith("codex-api:"):
            continue
        lots = []
        for lot in key.get("judged") or []:
            if not isinstance(lot, dict) or lot.get("kind") != "gift":
                continue
            if lot.get("usable") is not True or lot.get("reliable") is not True:
                continue
            est, margin, rep = _num(lot.get("est")), _num(lot.get("margin")), _at(lot.get("reported_at"))
            raw, exp = lot.get("expires_at"), _at(lot.get("expires_at"))
            if raw is not None and exp is None:      # an expiry is written but unreadable: ⛔ treat as never expiring
                continue
            if est is None or margin is None or rep is None or (exp is not None and exp <= now):
                continue
            lots.append((est, margin, rep, exp if exp is not None else float("inf")))
        if not lots:
            continue
        left, since = sum(x[0] for x in lots), min(x[2] for x in lots)
        remaining = left - spent(since)
        margin = sum(x[1] for x in lots)
        if remaining > margin:
            out.append(Gift(account, remaining, margin, min(x[3] for x in lots), left, since))
    return sorted(out, key=lambda g: g.expires_at)


def _host_ok() -> bool:
    from ..hostid import host_id
    try:
        return host_id() == HOST
    except (OSError, ValueError, RuntimeError, LookupError):
        return False


def _read_keys() -> list:
    out = PC.call("credit_list", {}, timeout=POOL_TIMEOUT_S)
    res = out.get("result") if isinstance(out, dict) else None
    keys = res.get("keys") if isinstance(res, dict) else None
    if not isinstance(keys, list):
        raise PC.PoolToolError("credit_list", "no keys in the reply")
    return keys


_MEMO: dict = {}
_clock = time.monotonic


def gifts(now: float | None = None) -> tuple[list[Gift], str]:
    """Which keys have gifted credit to spend now (soonest-expiring first) → (list, "") or ([], one-line reason). ⛔ Never raises (asked on every chain build)."""
    try:
        if not _host_ok():
            return [], f"runs only on {HOST} (the key stays on that machine)"
        if load_conf() is None:
            return [], "config off or unreadable (config/openai_api.toml)"
        hit = _MEMO.get("keys")
        if hit is None or _clock() >= hit[0]:
            try:
                keys, why = _read_keys(), ""
            except Exception as e:  # noqa: BLE001 —— pool unreadable = inestimable; cached too, ⛔ slowing callers by re-asking
                keys, why = [], f"pool can't read credit ({type(e).__name__})"
            hit = _MEMO["keys"] = (_clock() + CACHE_S, keys, why)
        if hit[2]:
            return [], hit[2]
        got = view(hit[1], time.time() if now is None else now, spent_since)
        return got, "" if got else "no gifted credit left to spend in the pool (used up / expired / inestimable)"
    except Exception as e:  # noqa: BLE001 —— ledger unreadable / malformed reply: inestimable
        return [], f"can't estimate the gifted balance ({type(e).__name__})"


def _lock_within(lock, seconds: float) -> bool:
    """Take the ledger lock with a time limit (a blocking flock would make short-deadline tasks degrade far too late)."""
    until = _clock() + seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if _clock() >= until:
                return False
            time.sleep(0.05)


def _note(row: dict) -> None:
    """Amend the ledger after sending (actual / cancel pre-record): a failed write (disk full etc.) only warns, the pre-recorded worst stays; ⛔ losing a paid answer over it."""
    try:
        record_spend(row)
    except OSError as e:
        LOG.warning("can't amend openai_api spend ledger (%s), counting the pre-recorded worst case", type(e).__name__)


def reserve(row: dict, gift: Gift, worst: float, takes: float) -> bool:
    """Balance check and worst-cost pre-record under one file lock (concurrent processes ⛔ all spending the same balance). Not enough, or the gift expires within the
    `takes` seconds this order may run → False, nothing recorded; TimeoutError if the lock can't be taken in the time left."""
    with open(f"{spend_path()}.lock", "a", encoding="utf-8") as lock:
        if not _lock_within(lock, max(0.0, takes - MIN_POST_S)):        # closing releases the lock
            raise TimeoutError("waiting for the ledger lock exceeded this order's time limit")
        if gift.expires_at <= time.time() + takes or gift.pool_left - spent_since(gift.since) - worst <= gift.margin:
            return False
        record_spend(row)
        return True


# ---------------------------------------------------------------- key (from the pool; ⛔ not written, not printed)

def pick_key(wanted, until: float = float("inf")) -> tuple[str, str, str, str]:
    """→ (key, key fingerprint, account id, "") or ("", "", "", reason). Avoid all subscription accounts so the pool lands on the paid slot; the pool decides which key,
    but it must be one in `wanted` (accounts with gifted credit) and this must be the pool's machine. `until` = this order's `_clock` deadline."""
    def budget() -> float:
        left = until - _clock() - MIN_POST_S
        if left <= 0:
            raise TimeoutError("picking exceeded this order's time limit")
        return min(PC.TIMEOUT_S, left)

    try:
        rows = PC.account_list("codex", timeout=budget())
        avoid = [f"codex:{r['name']}" for r in rows if r.get("name")]
        for _ in range(PICK_MAX):
            out = PC.pick_family({"family": "codex", "caller": CALLER, "allow_paid": True, "no_keys": False,
                                  "avoid": list(avoid), "machine": PF.machine_key() or None}, timeout=budget())
            pick = CX.parse(out)
            if not (pick.is_choice and pick.paid and pick.account and pick.account not in wanted
                    and pick.account not in avoid):
                break
            avoid.append(pick.account)                   # got a key without gifted credit: avoid and ask again
    except TimeoutError as e:
        return "", "", "", str(e)
    except PC.PoolError as e:
        return "", "", "", f"account pool did not answer: {type(e).__name__}"
    remote = out.get("remote") if isinstance(out.get("remote"), dict) else {}
    if not remote.get("pool_host"):
        return "", "", "", "pool says this is not its machine (the key stays there)"
    if not (pick.is_choice and pick.paid and pick.account in wanted and pick.usable):
        return "", "", "", (f"pool didn't give a key with gifted credit (wanted {' / '.join(wanted)}, got {pick.account or pick.kind}"
                            f"{'; ' + pick.why if pick.why else ''})")
    key = str(pick.env.get("CODEX_API_KEY") or "")
    return (key, pick.key_sha, pick.account, "") if key else ("", "", "", "no key in the pool's paid slot")


# ---------------------------------------------------------------- request

Post = Callable[[str, dict, bytes, float], "tuple[int, str]"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """No redirects: urllib following 301/302/303 would carry Authorization (the key) to the new address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _read_by(resp, until: float) -> str:
    """Read in chunks to the end; raise past `until` (closing the connection, ⛔ letting a trickling reply hang forever)."""
    parts = []
    while chunk := resp.read1(65536):
        parts.append(chunk)
        if _clock() > until:
            raise TimeoutError("whole request exceeded the time limit")
    return b"".join(parts).decode("utf-8", errors="replace")


def _post(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, str]:
    """HTTP error codes returned normally; timeout (including reading the whole reply longer than `timeout`) raises TimeoutError, can't connect / cut mid-read raises OSError."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    until = _clock() + timeout
    try:
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return resp.status, _read_by(resp, until)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, _read_by(e, until)
    except http.client.HTTPException as e:
        raise OSError(f"incomplete reply: {type(e).__name__}") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise TimeoutError(str(e.reason)) from None
        raise OSError(str(e.reason)) from None


def _within(post: Post, url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, str]:
    """urllib's timeout is per socket operation (a trickling peer never times out): add a total limit. After timeout the daemon thread cleans up,
    cost counted as the pre-recorded worst."""
    box: queue.Queue = queue.Queue(1)

    def work() -> None:
        try:
            box.put((post(url, headers, body, timeout), None))
        except Exception as e:                    # re-raised as is in the calling thread
            box.put((None, e))

    threading.Thread(target=work, daemon=True, name="openai-api-post").start()
    try:
        got, err = box.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError("whole request exceeded the time limit") from None
    if err is not None:
        raise err
    return got


def request_body(task: AgentTask, model: str, effort: str, max_output: int) -> dict:
    content: list[dict] = [{"type": "input_text", "text": task.prompt}]
    for p in task.images:
        kind = mimetypes.guess_type(str(p))[0] or "image/jpeg"
        data = base64.b64encode(Path(p).read_bytes()).decode("ascii")
        content.append({"type": "input_image", "detail": "high",     # ⛔ auto: original-size tokens would exceed the estimate's `image_tokens`
                        "image_url": f"data:{kind};base64,{data}"})
    body = {"model": model, "input": [{"role": "user", "content": content}], "store": False,
            "service_tier": "default",               # estimate at standard price: ⛔ following the project default into a pricier tier
            "max_output_tokens": max_output}
    if effort:
        body["reasoning"] = {"effort": effort}
    return body


def output_text(doc: dict) -> str:
    return "".join(str(c.get("text") or "") for o in doc.get("output") or [] if isinstance(o, dict) and o.get("type") == "message"
                   for c in o.get("content") or [] if isinstance(c, dict) and c.get("type") == "output_text")


class OpenAIApiBackend:
    name = NAME

    def __init__(self, post: Post | None = None):
        self._post = post or _post

    def run(self, task: AgentTask, cwd: Path | None = None, **_) -> Attempt | tuple[Attempt, str]:
        if task.tools != "none":
            return Attempt(NAME, "skipped", "work that needs tools / repo access doesn't go direct")
        started = _clock()
        got, why = gifts()
        if not got:
            return Attempt(NAME, "unavailable", why)
        conf = load_conf()
        if conf is None:
            return Attempt(NAME, "unavailable", "config off or unreadable")
        from . import modeltiers as MT
        tier = MT.resolve("codex", task.tier)           # model / effort share codex's row (Alex changes one place on the panel)
        model = task.codex_model or tier.model          # call site named a model / effort: follow it, as the codex tier does
        effort = MT.cap_cloud_effort(task.codex_effort or tier.effort, "codex")
        if bad := MT.check_cloud_model_allowed(model):
            return Attempt(NAME, "unavailable", bad)
        worst = conf.cost(model, len(task.prompt.encode("utf-8")) + OVERHEAD_TOKENS + conf.image_tokens * len(task.images),
                          conf.max_output_tokens)       # UTF-8 bytes ≥ tokens: upper bound for input
        if worst is None:
            return Attempt(NAME, "unavailable", f"model {model or '(unset)'} has no price, can't estimate cost")
        affordable = [g.account for g in got if g.remaining - worst > g.margin]
        if not affordable:
            return Attempt(NAME, "unavailable", f"worst case ${worst:.2f} this time would go below the safety margin")
        key, key_sha, account, why = pick_key(affordable, started + task.timeout_sec)
        left = task.timeout_sec - (_clock() - started)           # picking time counts against this order
        if left <= MIN_POST_S:
            return Attempt(NAME, "timeout", "picking used up almost all of this order's time, no request sent")
        if not key:
            return Attempt(NAME, "unavailable", why)
        body = json.dumps(request_body(task, model, effort, conf.max_output_tokens), ensure_ascii=False).encode("utf-8")
        row = {"id": uuid.uuid4().hex, "at": time.time(), "account": account, "model": model, "task": task.name,
               "cost": round(worst, 6)}
        try:
            gift = next(g for g in got if g.account == account)
            if not reserve(row, gift, worst, left):              # record the worst first: killed / timed out isn't under-counted
                return Attempt(NAME, "unavailable", "balance just taken by another call, or the gift is about to expire")
        except TimeoutError as e:                                # subclass of OSError, must come first
            return Attempt(NAME, "timeout", f"{e}, no request sent")
        except OSError as e:
            return Attempt(NAME, "unavailable", f"direct-call spend ledger not readable / writable ({type(e).__name__})")
        left = task.timeout_sec - (_clock() - started)           # waiting for the ledger lock counts too
        if left < MIN_POST_S:
            _note({**row, "cost": 0})                            # nothing sent: cancel the pre-record
            return Attempt(NAME, "timeout", "waiting for the ledger lock used up almost all of this order's time, no request sent")
        try:
            status, text = _within(self._post, URL, {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                                   body, left)
        except TimeoutError:
            _note({**row, "at": time.time()})            # `at` = reply time: deducted even if a billing reading falls mid-request
            return Attempt(NAME, "timeout", f"no reply in {task.timeout_sec} s (unknown whether charged, counted worst case)")
        except OSError as e:
            _note({**row, "at": time.time()})
            return Attempt(NAME, "failed", f"can't connect to OpenAI: {scrub(str(e))[:200]} (counted worst case)")
        row["at"] = time.time()
        if status != 200:
            _note({**row, "cost": 0 if 400 <= status < 500 else row["cost"]})   # 4xx not accepted; 5xx / redirect may have run
            return self._refused(account, key, key_sha, status, text, task.timeout_sec - (_clock() - started))
        _note(row)
        try:
            doc = json.loads(text)
            usage = doc.get("usage") or {}
            tin, tout = _num(usage.get("input_tokens")), _num(usage.get("output_tokens"))
            answer = output_text(doc)
            done = str(doc.get("status") or "")
        except (ValueError, AttributeError, TypeError):
            return Attempt(NAME, "failed", "OpenAI returned unreadable content (counted worst case)")
        if tin is not None and tout is not None:
            row = {**row, "cost": round(conf.cost(model, tin, tout), 6), "input_tokens": int(tin), "output_tokens": int(tout)}
            _note(row)
        if done != "completed":
            return Attempt(NAME, "failed", f"answer incomplete (status={done or 'none'})")
        return Attempt(NAME, "ok", f"{account} {model}, about ${row['cost']:.4f}"), answer

    def _refused(self, account: str, key: str, key_sha: str, status: int, text: str, left: float) -> Attempt:
        """Rejected: whether it's this key's problem (no money / limit / bad key) is the pool's call; if so report it; unrecognized / transient isn't the account's fault."""
        why = f"HTTP {status}: {scrub(text.replace(key, '<打码>'))}"
        total = max(2.0, left)                  # even near the deadline allow 2 s (the pool should learn of a bad key); shared by judge and report
        until = _clock() + total
        kind = PC.judge_text(why, "api", "full", timeout=min(PC.JUDGE_TIMEOUT_S, total / 2)).kind
        outcome = {"quota_exhausted": "limited", "auth_failed": "auth_failed"}.get(kind, "")
        if outcome:
            CX.report(account, outcome, reason=why, key_sha=key_sha,       # unsendable → pending queue
                      call_fn=lambda args: PC.report_outcome(
                          args, timeout=max(0.1, min(PC.JUDGE_TIMEOUT_S, until - _clock()))))
            _MEMO.clear()
        state = {"limited": "rate_limited", "auth_failed": "auth"}.get(outcome, "rate_limited" if status == 429 else "failed")
        return Attempt(NAME, state, why[:300])
