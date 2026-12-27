# -*- coding: utf-8 -*-
"""gideon-doctor persistence: `<state dir>/doctor/`. Both the bot process and the scheduled step write here, so every
read-modify-write takes a flock.

- `cases.json`: intervention cases {id: case}; `keys`: dedup key (thread + the bot reply complained about) -> case id,
  so the same problem in the same thread is handled once;
- `turns.json`: the last few turns per thread: the person's message / bot reply / capabilities called (status + receipt
  summary) / thinking effort. On intervention, "the turn complained about" is given to the expert (requirement: which
  capabilities and receipts, which model tier, whether thinking was on);
- `ledger.jsonl`: one line per cloud call (case, tier, duration, result); cases per home-time-zone day -> daily cap.
Only messages of the `WATCHED` people are recorded (turns carry actor); callers mask secrets before passing text in.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from ..agents.base import state_dir
from ..core.store import confirm_request_id
from ..timeutil import home_tz

#: whose complaints the doctor steps in on: the owner plus Sam / grandma (they only get the corrected answer; details go to Alex only).
OWNER = "alex"
FAMILY = ("sam", "grandma")
WATCHED = (OWNER, *FAMILY)
NAMES = {"alex": "Alex", "sam": "Sam", "grandma": "奶奶"}

LOOKBACK_S = 30 * 60             # a family member saying "wrong" in the main chat (no thread): how far back to look for that exchange
TURNS_PER_THREAD = 6
MAX_THREADS = 300
MAX_CASES = 500
TEXT_CAP = 1500         # persisted message / reply cap (long replies truncated; enough for the expert to see what went wrong)
CALL_CAP = 400          # cap for one capability call's args / result summary
SUBJECT_RE = re.compile(r'"subject"\s*:\s*"([^"\\]{4,200})"')

ACTIVE = ("new", "judged", "retry")          # statuses the scheduled step still processes
DONE = ("filed", "answered", "noted", "sending", "unknown", "stuck")   # intervened / possibly replied or filed (counted for dedup / per-thread cap)
# stuck = the backlog item sat in the outbox past the wait for the DB (run.LAND_MAX_S): it may still land later, so the dedup key isn't released to a new case (claim_key releases only the others)


def root() -> Path:
    return state_dir() / "doctor"


def _dir() -> Path:
    """Create the dir and tighten it to 0700: it holds Alex's messages / capability result summaries and must not be
    readable by other local users (the default umask 022 would give 755)."""
    d = root()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if d.stat().st_mode & 0o077:
        os.chmod(d, 0o700)
    return d


@contextmanager
def run_lock():
    """Scheduled-step mutex (non-blocking): if cron starts a run while the previous one is still waiting on the cloud
    (up to 15 minutes per call), the new run yields, so a case is never processed twice concurrently."""
    with (_dir() / ".run.lock").open("w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@contextmanager
def txn(name: str, default):
    """`with txn("cases.json", {}) as data:` read-modify-write transaction; atomically written back on exit."""
    d = _dir()
    with (d / f".{name}.lock").open("w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        p = d / name
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = default          # a corrupt read (permissions / truncated JSON) still raises: never write back an empty state over all cases / keys
        yield data
        tmp = p.with_name(f".{name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)


def load(name: str, default):
    try:
        return json.loads((root() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def day(ts: float) -> str:
    return datetime.fromtimestamp(ts, home_tz()).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ turn ring

def mask(text: str) -> str:
    """Mask before persisting (same patterns as for the cloud): plaintext credentials never enter long-lived state files."""
    from ..agents.high import scrub_for_cloud
    return scrub_for_cloud(text or "")


def _scrub(v):
    """Mask string by string before JSON encoding: escaping removes newlines, so "value on the line after the label" would be missed."""
    if isinstance(v, str):
        return mask(v)
    if isinstance(v, dict):
        return {k: _scrub(x) for k, x in v.items()}
    return [_scrub(x) for x in v] if isinstance(v, (list, tuple)) else v


def _short(v, cap: int) -> str:
    s = v if isinstance(v, str) else json.dumps(_scrub(v), ensure_ascii=False, default=str)
    return mask(s)[:cap]


VIA = {"body": "原信正文里写明的联系邮箱", "from": "对方来信的发件或回信地址", "to": "Alex 以前给它写过"}     # proof text goes into the Chinese expert prompt: Chinese by design


def mail_proof(res) -> list[str]:
    """"Which address, from where" in a Gmail receipt: extracted separately so it ⛔ gets truncated with the whole receipt (the review states the address source from it)."""
    if isinstance(res, dict) and isinstance(res.get("receipt"), dict):
        res = res["receipt"].get("result")
    if not isinstance(res, dict):
        return []
    found = [f"{c.get('to')} = {VIA.get(c.get('via'), '来源没记')}(来信发件人 {c.get('sender') or '没记'})"
             for c in (res.get("candidates") or [])[:4] if isinstance(c, dict)]
    senders = [m.get("from") for m in res.get("messages") or [] if isinstance(m, dict) and not m.get("alex") and m.get("from")]
    if "found" in res:
        found.insert(0, ("读到原信" + ("" if res.get("complete", True) else "(不完整)")) if res["found"]
                     else f"没找到原信:{res.get('reason') or ''}")
    return [mask(x) for x in found + [f"原信发件人 {a}" for a in dict.fromkeys(senders)]][:6]


def call_summary(calls) -> list[dict]:
    """agent.handle calls -> capability / args / status / receipt summary (truncated; never the full result)."""
    out = []
    for c in calls or ():
        if not isinstance(c, dict):
            continue
        res = c.get("result")
        rec = res.get("receipt") if isinstance(res, dict) else None
        cap = str(c.get("capability") or "")
        found = SUBJECT_RE.findall(json.dumps(res, ensure_ascii=False, default=str)) if cap.startswith("gmail.") else []
        mail = cap.startswith("gmail.")
        proof = mail_proof(res) if mail else []
        if mail and c.get("status") == "succeeded":
            res = rec = None        # a successful mail receipt carries the original body (masking misses some one-time links): ⛔ persist, keep only proof / subjects
        out.append({"cap": cap, "status": str(c.get("status") or ""), **({"proof": proof} if proof else {}),
                    **({"subjects": [mask(x) for x in dict.fromkeys(found)][:5]} if found else {}),
                    "args": _short(c.get("args") or "", CALL_CAP),
                    "result": _short(res, CALL_CAP) if res is not None else "",
                    **({"receipt": _short(rec, 200)} if rec else {})})
    return out[:12]


def user_said(thread: str, mid: str, text: str, *, now: float, actor: str = OWNER, chat: str = "") -> list[str]:
    """Record one message of actor in this thread; -> the **same person's** earlier messages in the thread (excluding this one, for repeat detection)."""
    with txn("turns.json", {}) as data:
        rows = data.setdefault(thread, [])
        prior = [r["user"] for r in rows if r.get("mid") != mid and r.get("user") and r.get("actor", OWNER) == actor]
        if not any(r.get("mid") == mid for r in rows):
            rows.append({"mid": mid, "ts": now, "user": mask(text)[:TEXT_CAP], "actor": actor, "chat": chat})
        data[thread] = rows[-TURNS_PER_THREAD:]
        if len(data) > MAX_THREADS:
            for k in sorted(data, key=lambda k: (data[k][-1].get("ts", 0) if data[k] else 0))[:len(data) - MAX_THREADS]:
                data.pop(k, None)
    return prior


def mark_complaint(thread: str, mid: str, flag: bool = True) -> None:
    """This turn was a complaint: it and the bot's reply to it ⛔ count as the exchange a later "wrong" refers to."""
    with txn("turns.json", {}) as data:
        for r in data.get(thread) or []:
            if r.get("mid") == mid:
                r["complaint"] = flag


def held_summary(held, mid: str = "") -> list[dict]:
    """Write operations held this turn (args on the confirm card): the review compares against them; once the card is clicked / expired they are gone from pending.json.
    rid = idempotency key used when executing it, computed from the **original args** (stored args are masked and truncated, so it can't be recomputed later); used to match receipts."""
    return [{"cap": str(h.get("cap") or ""), "args": {k: _short(v, TEXT_CAP) for k, v in (h.get("args") or {}).items()},
             "rid": confirm_request_id(mid, str(h.get("cap") or ""), h.get("args") or {})}
            for h in held or () if isinstance(h, dict)][:8]


def bot_replied(thread: str, mid: str, *, reply: str, calls=(), effort: str = "", why: str = "", path: str = "",
                actions=(), held=(), now: float | None = None) -> None:
    """What the bot replied this turn, which capabilities it called, thinking effort (empty = not recorded), which route, which writes were held.
    Adds a row if the turn is missing (message never recorded)."""
    with txn("turns.json", {}) as data:
        rows = data.setdefault(thread, [])
        row = next((r for r in rows if r.get("mid") == mid), None)
        if row is None:
            row = {"mid": mid, "ts": time.time(), "user": ""}
            rows.append(row)
        row.update({"replied_at": now if now is not None else time.time(), "reply": mask(reply)[:TEXT_CAP], "calls": call_summary(calls), "effort": effort or "未记录",
                    "escalate": why or "", "path": path or "",
                    "actions": [str(a) for a in actions or ()], "held": held_summary(held, mid)})
        data[thread] = rows[-TURNS_PER_THREAD:]


def turns(thread: str) -> list[dict]:
    return list(load("turns.json", {}).get(thread) or [])


def row_of(mid: str) -> dict:
    """The turn of this message in any thread; not recorded → {}."""
    return next((r for rows in load("turns.json", {}).values() for r in rows if r.get("mid") == mid), {})


def last_exchange(actor: str, chat: str, *, before_ts: float, exclude: str) -> dict:
    """The same person's latest exchange in the **same chat** within LOOKBACK_S before before_ts; the reply must also have arrived before before_ts
    (a reply sent after the complaint isn't what was complained about). None → {}."""
    if not chat:
        return {}
    rows = [r for rs in load("turns.json", {}).values() for r in rs
            if r.get("actor") == actor and r.get("chat") == chat and r.get("mid") != exclude and r.get("reply")
            and not r.get("complaint")
            and before_ts - LOOKBACK_S <= r.get("ts", 0) <= before_ts and r.get("replied_at", 0) <= before_ts]
    return max(rows, key=lambda r: r.get("ts", 0), default={})


# ------------------------------------------------------------------ intervention cases

def new_case(**fields) -> dict:
    """File a new case (status=new); if the same message (mid) already has one, return it (Feishu redelivery /
    batch reruns must not create duplicates)."""
    now = fields.pop("now", None) or time.time()
    with txn("cases.json", {"cases": {}, "keys": {}}) as data:
        cases = data.setdefault("cases", {})
        mid = fields.get("mid")
        for c in cases.values():
            if mid and c.get("mid") == mid:
                return dict(c)
        cid = "dc-" + secrets.token_hex(4)
        case = {"id": cid, "ts": now, "status": "new", "tries": 0, "log": [{"at": now, "text": "triggered: " + fields.get("rule", "")}],
                **fields}
        cases[cid] = case
        if len(cases) > MAX_CASES:          # evict finished cases only (never drop pending ones); drop dedup keys pointing at evicted cases
            old = sorted((k for k in cases if cases[k].get("status") not in ACTIVE), key=lambda k: cases[k].get("ts", 0))
            gone = set(old[:len(cases) - MAX_CASES])
            for k in gone:
                cases.pop(k, None)
            keys = data.setdefault("keys", {})
            for k in [k for k, v in keys.items() if v in gone]:
                keys.pop(k, None)
        return dict(case)


def update(cid: str, *, log: str = "", **fields) -> dict:
    with txn("cases.json", {"cases": {}, "keys": {}}) as data:
        c = data.setdefault("cases", {}).get(cid)
        if c is None:
            raise KeyError(cid)
        c.update(fields)
        if log:
            c.setdefault("log", []).append({"at": time.time(), "text": log[:300]})
        return dict(c)


def claim_key(cid: str, key: str) -> str:
    """Claim a dedup key: -> the other case id already holding it, or "" (this case got it). Same problem in the same
    thread is handled once."""
    with txn("cases.json", {"cases": {}, "keys": {}}) as data:
        keys = data.setdefault("keys", {})
        owner = keys.get(key)
        held = data.get("cases", {}).get(owner) or {}
        answered = (held.get("fix") or {}).get("state") in ("sending", "sent", "unknown")   # a correction was already sent: ⛔ release the key to a new case
        if owner and owner != cid and (answered or held.get("status") not in ("failed", "not_unhappy", "no_prior", "capped")):
            return owner
        keys[key] = cid
        return ""


def cases() -> dict:
    return dict(load("cases.json", {}).get("cases") or {})


def get(cid: str) -> dict | None:
    return cases().get(cid)


# ------------------------------------------------------------------ ledger

def ledger_add(row: dict) -> None:
    d = _dir()
    with (d / ".ledger.lock").open("w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        with (d / "ledger.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def ledger(since_day: str = "") -> list[dict]:
    try:
        lines = (root() / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if not since_day or str(r.get("day", "")) >= since_day:
            out.append(r)
    return out


def cloud_cases_on(d: str) -> set[str]:
    """Case ids that really used the cloud on this (home-time-zone) day; dev-session dry-runs don't count."""
    return {str(r.get("case")) for r in ledger(d) if r.get("day") == d and r.get("tier") == "cloud" and not r.get("dry")}
