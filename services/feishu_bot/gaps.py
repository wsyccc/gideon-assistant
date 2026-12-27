# -*- coding: utf-8 -*-
"""Capability-gap self-learning: persistence and approval. The assistant can't answer → record a gap → (gapwatch DMs
a proposal to the owner) → the owner replies with a confirm word in the proposal thread → code files a backlog item.
This file is **deterministic code**; no model involved:

- `record`: gap record (asker, original text, message_id, thread). The original text comes from the Feishu event, never
  the model's paraphrase. Similar gaps are deduplicated (literal normalization + bigram similarity); at most
  MAX_GAPS_PER_DAY per day; gaps the owner declined are not raised again for DROP_COOLDOWN_DAYS days.
- `handle_reply`: only the **owner's** replies in the **proposal thread** count (typed fallback besides the buttons).
  Confirm word / explicit decline → resume this gap's decision thread (`gapdecide.reply`, the shared decision node:
  filing = `schedule`, auto, carries the gap id, dedup first) and reply with the real result; unclear replies ask back and
  change nothing. Replies from the spouse or anyone else don't count (they can't reach the owner's DM thread anyway;
  identity is re-checked here). Diagram in docs/design/capability-gap-flow.md.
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

from gideon.coord import filing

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


def schedule(g: dict, bl, *, request_id: str = "") -> object:
    """File a backlog item for a gap (auto=True → dispatch queue). Dedup first by the gap id in the notes (= this flow's
    read-back), so a crash redelivery / the decision thread re-entering execute never files a second item; request_id
    (idempotency key of this run of the decision thread) is kept in the notes. New capability code is always implemented
    by gideon-dev (same as intake: features belong to it); the proposal's owning expert goes into acceptance and notes."""
    tag = f"gap {g['id']}"
    if old := filing.already(bl.items(), tag):
        return old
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
             f"Approved by the owner in the Lark proposal thread{(' (' + request_id + ')') if request_id else ''}. {('Owner amendments (adjust the plan accordingly): ' + g['owner_note'] + '. ') if g.get('owner_note') else ''}Risks: {'; '.join(plan.get('risks') or []) or 'not assessed'}")
    return filing.file(bl, title, kind="feature", priority="P2", expert="gideon-dev", acceptance=acc, notes=notes, auto=True, newer_wins=True,
                       topic=str(g.get("thread") or ""), source=tag)


import re as _re

from gideon import askwords

# Owner reply keywords and the replies below are Chinese by design.
#: the single source of "which replies to a proposal card file the item": the card text shows the first 3 (gapwatch.compose),
#: the bot judges confirmation with the whole list (is_proposal_yes); ⛔ never write text and rule separately — a card once
#: offered 「可以(或 做 / 好)」 while the rule accepted only 「做」, so replying 「可以」 was bounced.
PROPOSAL_YES = ("可以", "做", "好", "好的", "可以的", "行", "做吧", "确认", "确认执行", "执行", "执行吧", "ok", "yes", "go")
#: "confirm word first + amendments" uses the same list (longest first: the regex takes the first match, ⛔ 「确认执行」 cut off by 「确认」)
_CONFIRM_HEAD = tuple(sorted(PROPOSAL_YES, key=len, reverse=True))


def _norm(s: str) -> str:
    return _re.sub(r"[\s。!！.,，~～、]+", "", s or "").lower()


def is_proposal_yes(text: str) -> bool:
    """The whole sentence is one confirm word (whitespace / punctuation removed; questions like 「可以吗」「做不做」 don't count); typed words like 「修 / 加」 use the same list (askwords)."""
    return _norm(text) in PROPOSAL_YES or askwords.is_yes(text)


#: typed confirm words (修 / 加 …) also count with amendments; long sentences starting with them are common (「加班吗」), so a separator must follow
_TYPED_YES = tuple(sorted(askwords.YES - set(PROPOSAL_YES), key=len, reverse=True))


def yes_with_note(text: str) -> bool:
    """"confirm word + punctuation + amendments" (e.g. 「可以,标题改成 X」), same confirm word list."""
    words = "|".join(_re.escape(w) for w in sorted({*PROPOSAL_YES, *_TYPED_YES}, key=len, reverse=True))
    return bool(_re.match(rf"^\s*(?:{words})(?![a-z])\s*[，,：:。.!！、]\s*\S", text or "", _re.I))


def why_not_taken(*, on_proposal: bool, ambiguous: bool, changed: bool, word_ok: bool, gap: dict | None = None) -> str:
    """When a confirmation is not taken, say why (⛔ puzzling lines like "the proposal was not changed"), with the gap's real state:
    already filed / already declined are said as such (on redelivery / two replies the first one filed it); only a still-pending one says nothing was filed."""
    g = gap or {}
    gap_id, st = g.get("id", ""), g.get("status", "")
    if st == "scheduled":
        return f"缺口 {gap_id} 已经建了排期 {g.get('backlog_id') or ''},不用再回。"
    if st == "dropped":
        return f"缺口 {gap_id} 已记为不做;要重新做请直接说一声。"
    tag = f"缺口 {gap_id} " if gap_id else ""
    if ambiguous:
        why = "话题里同时有别的待确认,这条回复没指明是回方案的,我不确定你批的是哪一个(直接点方案卡上的按钮最准)"
    elif not on_proposal:
        why = "这条回复没有挂在方案消息上"
    elif changed:
        why = "方案在你回复前刚更新过,请看最新的方案再回"
    elif not word_ok:
        why = "没认出是确认还是不做"
    else:
        why = "这次没接住"
    return f"{why}。{tag}还没建排期,请点方案卡上的按钮。"
_DECLINE = ("不做", "别做", "先别", "不要", "算了", "不用", "不需要", "取消", "不搞")


def classify_reply(text: str, confirmed: bool) -> tuple[str, str]:
    """→ (verdict, note). verdict: confirm (note = amendments) / decline / unclear (ask back, don't drop).
    Check explicit declines first ("先别做" "hold off" must not be captured by "做" "do"), then a leading confirm word
    ("做 但是…" "do, but…" = approve + amendments)."""
    t = (text or "").strip()
    low = t.lower()
    if any(w in low for w in _DECLINE) or askwords.is_no(text) or _re.match(r"^no\b", low):
        return "decline", ""
    if confirmed:
        return "confirm", ""
    m = _re.match(r"^(" + "|".join(_re.escape(w) for w in _CONFIRM_HEAD) + r")(?![a-z])[\s,，。.!！:：、~～]*(.*)$", low, _re.S)
    if m:
        rest = m.group(2)
        return "confirm", t[len(t) - len(rest):].strip() if rest else ""
    m = _re.match(r"^(?:" + "|".join(_re.escape(w) for w in _TYPED_YES) + r")\s*[，,。.!！:：、~～]\s*(.+)$", low, _re.S)
    if m:
        return "confirm", t[len(t) - len(m.group(1)):].strip()
    return "unclear", ""


def handle_reply(st: Path, key: str, actor_id: str, text: str, confirmed: bool, bl_factory, *,
                 now: float | None = None) -> str | None:
    """key = thread root message id. Not a proposal thread / not the owner / gap no longer pending → None (back to the normal conversation flow).
    Confirm / decline both go to the decision thread (`gapdecide.reply`): the same interrupt as the button, first come wins, ⛔ no filing on both paths."""
    now = now if now is not None else time.time()
    g = find_by_proposal(load(st), key)            # most messages aren't proposal threads: read only, don't touch the file
    if g is None or g["status"] != "proposed" or actor_id != APPROVER:
        return None
    verdict, note = classify_reply(text, confirmed)
    if verdict == "unclear":     # neither confirm nor explicit decline: no drop, no cooldown, ask back
        return (f"这条我没确定你是要做还是不做(缺口 {g['id']} 还在待批准,还没建排期)。"
                "要做或不做请点方案卡上的按钮;要改直接说怎么改。")
    from . import gapdecide as GD
    return GD.reply(st, g, "do" if verdict == "confirm" else "skip", bl_factory, now=now, said=text or "", note=note or "")
