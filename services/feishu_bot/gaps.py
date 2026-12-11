# -*- coding: utf-8 -*-
"""Capability-gap self-learning: persistence and approval. The assistant can't answer → record a gap → (gapwatch DMs
a proposal to the owner) → the owner replies with a confirm word in the proposal thread → code files a backlog item.
This file is **deterministic code**; no model involved:

- `record`: gap record (asker, original text, message_id, thread). The original text comes from the Feishu event, never
  the model's paraphrase. Similar gaps are deduplicated (literal normalization + bigram similarity); at most
  MAX_GAPS_PER_DAY per day; gaps the owner declined are not raised again for DROP_COOLDOWN_DAYS days.
- `handle_reply`: only the **owner's** replies in the **proposal thread** count. Confirm word → `backlog add` (auto,
  carries the gap id, dedup first) and reply "已排期 bl-xxx" ("scheduled bl-xxx"); anything else = declined, recorded as dropped. Replies from
  the spouse or anyone else don't count (they can't reach the owner's DM thread anyway; identity is re-checked here).
- State file `<state dir>/feishu/gaps.json`; read-modify-write under flock (both the bot process and the gapwatch cron write it).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

APPROVER = "alex"                  # only this actor's confirm word in the proposal thread counts
MAX_GAPS_PER_DAY = 10               # max new gaps per day (beyond that, only count)
DROP_COOLDOWN_DAYS = 30
SIMILAR = 0.6                       # bigram Jaccard at or above this = same gap
ACTIVE = ("new", "proposed", "scheduled")
FILE = "gaps.json"
NOT_YET = "这个我还不会"            # fixed phrase in assistant replies (Chinese, user-facing); reply contains it without a gap report → code records one (used by gateway.agent)


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _bigrams(s: str) -> set:
    s = norm(s)
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


def similar(a: str, b: str) -> bool:
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return False
    return norm(a) == norm(b) or len(x & y) / len(x | y) >= SIMILAR


@contextmanager
def txn(st: Path):
    """Read-modify-write transaction: flock serializes bot and gapwatch; mutate data inside `with txn(st) as data:`, written back atomically on exit."""
    st.mkdir(parents=True, exist_ok=True)
    with (st / "gaps.lock").open("w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            data = json.loads((st / FILE).read_text())
        except (OSError, ValueError):
            data = {}
        data.setdefault("gaps", {})
        data.setdefault("daily", {})
        yield data
        tmp = (st / FILE).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(st / FILE)


def load(st: Path) -> dict:
    try:
        return json.loads((st / FILE).read_text())
    except (OSError, ValueError):
        return {"gaps": {}, "daily": {}}


def record(st: Path, *, original: str, missing: str, asker: str, asker_name: str, open_id: str,
           message_id: str, thread: str, now: float | None = None) -> dict:
    """Record a gap → {gap_id, outcome}: new / dup (merged into existing) / dropped-recent (owner just declined) / capped (daily limit hit, count only)."""
    now = now if now is not None else time.time()
    missing = (missing or "").strip()[:300] or "(模型没说明缺什么)"  # shown to the owner in the proposal (Chinese by design)
    with txn(st) as d:
        gaps = d["gaps"]
        for g in gaps.values():
            if not similar(g["missing"], missing):
                continue
            if g["status"] in ACTIVE:
                g["count"] = g.get("count", 1) + 1
                g.setdefault("askers", [])
                if asker not in g["askers"]:
                    g["askers"].append(asker)
                g["last_seen"] = now
                return {"gap_id": g["id"], "outcome": "dup"}
            if g["status"] == "dropped" and now - g.get("dropped_at", 0) < DROP_COOLDOWN_DAYS * 86400:
                return {"gap_id": g["id"], "outcome": "dropped-recent"}
        day = day_used(d, now)
        if day["gaps"] >= MAX_GAPS_PER_DAY:
            day["capped"] += 1
            return {"gap_id": "", "outcome": "capped"}
        day["gaps"] += 1
        gid = "cg-" + hashlib.sha256(f"{missing}|{message_id}|{now}".encode()).hexdigest()[:8]
        gaps[gid] = {"id": gid, "status": "new", "missing": missing, "original": (original or "")[:1000],
                     "asker": asker, "asker_name": asker_name, "asker_open_id": open_id,
                     "message_id": message_id, "thread": thread, "created": now, "last_seen": now,
                     "count": 1, "askers": [asker]}
        return {"gap_id": gid, "outcome": "new"}


def day_used(d: dict, now: float) -> dict:
    return d["daily"].setdefault(_day(now), {"gaps": 0, "proposals": 0, "capped": 0})


# ---------------------------------------------------------------- owner replies


def find_by_proposal(d: dict, key: str) -> dict | None:
    for g in d["gaps"].values():
        if g.get("proposal_mid") == key:
            return g
    return None


def schedule(g: dict, bl) -> object:
    """File a backlog item for a gap (auto=True → dispatch queue). Dedup first by the gap id in the notes, so a
    crash-redelivery never files a second item. New capability code is always implemented by gideon-dev (same as
    intake: features belong to it); the proposal's owning expert goes into acceptance and notes."""
    tag = f"gap {g['id']}"
    for it in bl.items():
        if tag in (it.notes or ""):
            return it
    plan = g.get("plan") or {}
    owner = plan.get("owner_expert") or "gideon-dev"
    cap = plan.get("capability_id") or ""
    acc = []
    if cap:
        acc.append(f"New capability {cap} ({'write' if plan.get('kind') == 'write' else 'read'}), registered under expert {owner}, enabled after on-device verification")
    else:
        acc.append(f"Close the capability gap: {g['missing']} (owning expert {owner})")
    acc += [f"Authorization / prerequisite: {s}" for s in plan.get("auth_steps") or []]
    acc.append(f"Verify live: the asker's original question \"{g['original'][:60]}\" gets answered; writes go through executor confirmation and read-back")
    title = f"[{g['id']}] {plan.get('title') or g['missing']}"[:150]
    notes = (f"{tag} (capability-gap self-learning). Asker {g['asker_name']}, original: {g['original'][:200]}. "
             f"Approved by the owner in the Lark proposal thread. {('Owner amendments (adjust the plan accordingly): ' + g['owner_note'] + '. ') if g.get('owner_note') else ''}Risks: {'; '.join(plan.get('risks') or []) or 'not assessed'}")
    return bl.add(title, kind="feature", priority="P2", expert="gideon-dev", acceptance=acc, notes=notes, auto=True)


import re as _re

# Owner reply keywords (Chinese by design).
_CONFIRM_HEAD = ("做吧", "做", "确认", "好的", "好", "可以", "执行", "ok", "yes", "行", "go")
_DECLINE = ("不做", "别做", "先别", "不要", "算了", "不用", "不需要", "取消", "不搞")


def classify_reply(text: str, confirmed: bool) -> tuple[str, str]:
    """→ (verdict, note). verdict: confirm (note = amendments) / decline / unclear (ask back, don't drop).
    Check explicit declines first ("先别做" "hold off" must not be captured by "做" "do"), then a leading confirm word
    ("做 但是…" "do, but…" = approve + amendments)."""
    t = (text or "").strip()
    low = t.lower()
    if any(w in low for w in _DECLINE) or _re.match(r"^no\b", low):
        return "decline", ""
    if confirmed:
        return "confirm", ""
    m = _re.match(r"^(" + "|".join(_re.escape(w) for w in _CONFIRM_HEAD) + r")(?![a-z])[\s,，。.!！:：、~～]*(.*)$", low, _re.S)
    if m:
        rest = m.group(2)
        return "confirm", t[len(t) - len(rest):].strip() if rest else ""
    return "unclear", ""


def handle_reply(st: Path, key: str, actor_id: str, text: str, confirmed: bool, bl_factory, *,
                 now: float | None = None) -> str | None:
    """key = thread root message id. Not a proposal thread / not the owner → None (back to the normal conversation flow)."""
    now = now if now is not None else time.time()
    if find_by_proposal(load(st), key) is None:      # most messages aren't proposal threads: don't touch the file
        return None
    with txn(st) as d:
        g = find_by_proposal(d, key)
        if g is None or g["status"] != "proposed" or actor_id != APPROVER:
            return None
        verdict, note = classify_reply(text, confirmed)
        # Replies to the owner below are user-facing (Chinese by design).
        if verdict == "unclear":     # neither confirm nor explicit decline: no drop, no cooldown, ask back
            return (f"这条我没确定你是要做还是不做(缺口 {g['id']} 还在待批准,没有改动)。"
                    "要做请回「做」(可以接着写修改意见),不做请回「不做」。")
        if verdict == "decline":
            g["status"], g["dropped_at"], g["drop_reply"] = "dropped", now, (text or "")[:100]
            return f"好的,这个不做了(缺口 {g['id']} 已记为 dropped,{DROP_COOLDOWN_DAYS} 天内同类不再提)。"
        if note:
            g["owner_note"] = note[:500]
        try:
            it = schedule(g, bl_factory())
        except Exception as e:  # noqa: BLE001 —— report backlog failure honestly; stay proposed so the owner can reply again
            return f"建排期失败({type(e).__name__}: {str(e)[:120]}),缺口 {g['id']} 仍待批准,再回一次「可以」重试。"
        g["status"], g["backlog_id"], g["scheduled_at"] = "scheduled", it.id, now
        return f"已排期 {it.id}(缺口 {g['id']},自动派给 gideon-dev 实现)。做好并部署后我会在这个话题里告诉你。"
