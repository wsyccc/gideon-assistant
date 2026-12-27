# -*- coding: utf-8 -*-
# Intent regexes below match the family's Chinese chat (Chinese by design); bot replies are Chinese too.
"""Coordinator entry point of the system bot. When the owner DMs the system bot or, in any system thread, says things like
"show the backlog / dispatch 1, 2, 3 / pause auto-dispatch / why xxx", **code** recognizes the intent, calls the
executor-registered backlog.* / queue.* / dispatch.status capabilities, reads back, then replies. No chat model involved.
Two graphs: `coordflow.py` = which path one message takes (analyse → propose); `coordplanflow.py` = one plan version waits for confirmation → file and enqueue.
This module keeps the public entry points, the intent regexes and `coord.json` reads / writes.
- Other "why / what happened" questions (devices, network, check-ins...) are NOT intercepted: return None and let the
  investigation chain Qwen -> Codex -> Claude handle them (`sysagent.py`).

- "Why" questions that name the backlog / dispatch / queue / an item id (`COORD_TOPIC_RE`) -> strong-model root-cause
  analysis (`coord.analyze`, Codex -> Claude) producing "root cause + planned fix + items to create". It **only replies
  with a plan and creates nothing**; the plan is stored as pending confirmation.
- Items are created (with the owner's words and evidence) and queued at the planned position only when the owner
  clicks confirm on the button card (typed "dispatch it / write it to the backlog / auto-dispatch" still counts); a change
  request regenerates the plan and asks again; clicking cancel discards it.
- Item done / stuck is reported in the original thread by `sysbot.progress()` (recorded in fixes.json under
  `<root>#<item id>`); when the whole batch finishes it says so.
- Items involving public exposure / vehicle control / spending money / login authorization are never auto-dispatched:
  items matched by `ops.risky` are created but not queued, and the owner is asked to authorize first.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from feishu_bot import sysbot
from gideon.coord import analyze as AN
from gideon.coord import ops

COORD_FILE = "coord.json"
APPROVER = sysbot.APPROVER
PAUSE_RE = re.compile(r"(暂停|先停|停止|停掉|(?<![特差分区辨识])别|不要).{0,6}(自动派|派活|派单|队列)|^(先)?暂停(自动派)?(吧|一下)?$")
RESUME_RE = re.compile(r"(恢复|继续|重新开始|重新开|开启|打开).{0,6}(自动派|派活|派单|队列)|^(恢复|继续)(吧|派)?$")
#: discussing pause / resume, not giving an order ("let's keep discussing pausing auto-dispatch" once resumed the queue)
DISCUSS_RE = re.compile(r"(讨论|聊聊|聊一下|说说|研究|考虑|想想|商量|评估)[^,，。;；!！]{0,8}(暂停|先停|停掉|停止|恢复|继续|重新开|开启|打开)")
QUEUE_TARGET = r"(?:自动派(?:活|单)?|派活|派单|队列)"
DIRECT_PAUSE_RE = re.compile(rf"(?:暂停|先停|停止|停掉|别|不要)\s*(?:一下\s*)?{QUEUE_TARGET}(?:一下)?")
DIRECT_RESUME_RE = re.compile(rf"(?:继续派|(?:恢复|继续|重新开始|重新开|开启|打开)\s*{QUEUE_TARGET})")
LIST_RE = re.compile(r"(看看|看下|看一下|看一眼|查看|列出|给我看|有哪些|现在).{0,6}排期|^排期(列表|情况)?$|排期.{0,3}(情况|怎么样|有啥|有什么)")
STATUS_RE = re.compile(r"派活(状态|进度|情况)|派到哪|队列(状态|里|情况)|在派什么|dispatch\s*status|做到哪")
WHY_RE = re.compile(r"为啥|为什么|怎么回事|什么原因|咋回事|怎么又|咋又")
NUMS_RE = re.compile(r"^\s*(?:把)?\s*(\d+(?:\s*[、,，和及]\s*\d+)*)\s*(?:号|条|个)?\s*(?:都|全都|全部)?\s*(?:去|给我|帮我)?\s*(?:派|入队|排上)(?:了|吧|掉|下去)?\s*$")
IDS_RE = re.compile(r"^\s*(?:把|帮我)?\s*((?:bl-[0-9a-f]{8}[\s、,，和及]*)+)(?:都|全部)?\s*(?:去|给我)?\s*(?:派|入队|排上)(?:了|吧|掉|下去)?\s*$")
#: jumping the queue accepts only a direct affirmative sentence (anything could sit between the item id and the verb, so "no need to put it first" also wrote the queue)
_LEAD = r"(?:(?:请|帮我|麻烦|把|将|先)\s*)*"
_MOVE = r"\s*(?:这(?:一)?[单条张]|这个单)?\s*(?:(?:也|直接|给我|帮我|现在|马上)\s*)*(?:插队(?!首)|插|放|排)\s*(?:到|在|去)?\s*"
_TAIL = r"(?:去|吧|了|一下)*[。!！]*(?:[ ,，]*(?:谢谢|辛苦了?))?[。!！]*"
AFTER_RE = re.compile(rf"{_LEAD}(bl-[0-9a-f]{{8}}){_MOVE}(bl-[0-9a-f]{{8}})\s*(?:之)?后(?:面|边)?{_TAIL}")
FRONT_RE = re.compile(rf"{_LEAD}(bl-[0-9a-f]{{8}}){_MOVE}(?:队列(?:的)?)?(?:最前面?|队首|第一(?:个|位)?){_TAIL}")
#: The coordinator only analyzes "why" in these topics: backlog / dispatch / queue / item ids (a question about a desktop PC
#: was once intercepted here and could not be answered from the backlog alone).
COORD_TOPIC_RE = re.compile(r"bl-[0-9a-f]{8}|排期|派活|派单|自动派|队列|单号|建单|(这|那|哪|第.)(一)?(单|张单)|dispatch", re.I)
CONFIRM_RE = re.compile(r"^(对|好的?|行|可以|没问题|嗯)?(就这样)?(写到排期|写进排期|写排期|派吧|自动派|派|做吧?|写吧|可以|就这样|按这个来)(吧|了|的)?$|^(对|好的?|行|可以|没问题)(的|吧)?$")
CANCEL_RE = re.compile(r"^(算了|不用了|先不|不修了?|取消|不做了?|不派了?)(吧|了)?$")


NEG_RE = re.compile(r"(不要|别|不用|不必|先别|无需|不需要|没必要)(再)?.{0,4}(暂停|先停|停)|(不要|(?<![特差分区辨识])别|不用|不必|先别|无需|不需要|没必要)[^,，。;；!！]*(插|放到|排到|恢复|继续)")
QUESTION_RE = re.compile(r"[吗?？]|是不是|有没有|了没|怎么|为啥|为什么|是否")


def _read(shared: Path) -> dict:
    try:
        return json.loads((shared / COORD_FILE).read_text())
    except (OSError, ValueError):
        return {}


def _run(ex, cap: str, params: dict, kind: str, sender: str, rid: str | None = None):
    out = ex.execute(cap, params, principal_kind=kind, principal_id=sender, request_id=rid)
    return out, (out.receipt.result if out.receipt else None) or {}


RETRYABLE = ("failed",)      # Executor semantics: failed = did not happen before any side effect and left a receipt
# (same id replays), so retrying with a new id is safe. rejected / needs_clarification are excluded: they leave no
# receipt and the same id really runs next time; rejected may also mean "same id, different params" (original step
# unknown), so a new id would re-run a write with an unknown outcome.


def _rid(mid: str, tag: str) -> str:
    return "co-" + hashlib.sha256(f"{mid}|{tag}".encode()).hexdigest()[:30]


#: Delivery records of the old version, cleared whenever the plan / numbered list is replaced. Confirmation only trusts
#: `plan_reply_mids`; clearing just `plan_reply_mid` would let a reply to the old plan dispatch a new plan that was never
#: delivered. Same for lists (an old list's reply ids would map onto new indices).
_PLAN_DELIVERY = {"plan_reply_mid": None, "plan_reply_mids": [], "plan_shown_ts": None}
_LIST_DELIVERY = {"listed_reply_mids": [], "listed_shown_ts": None}


def _remember(shared: Path, root: str, **kw) -> None:
    """Write this thread's record. A new plan (`plan` key) = version + 1, old delivery records cleared; with a new plan the previous "already filed" no longer counts."""
    if "plan" in kw:
        kw = {**_PLAN_DELIVERY, **({"confirmed": False} if kw["plan"] else {}), **kw}
    if "listed" in kw:
        kw = {**_LIST_DELIVERY, **kw}
    with sysbot.txn(shared, COORD_FILE) as d:
        cur = d.setdefault(root, {})
        if "plan" in kw:
            cur["version"] = int(cur.get("version") or 0) + 1
        cur.update(kw)
        if "listed" in kw:
            d["_last_listed"] = kw["listed"]


def _bump(shared: Path, root: str, version: int) -> int:
    """Bump the version alone (plan unchanged but that version's thread has finished) → new version; 0 if someone else changed it, seen under the lock."""
    with sysbot.txn(shared, COORD_FILE) as d:
        cur = d.setdefault(root, {})
        if int(cur.get("version") or 0) != version:
            return 0
        cur["version"] = version + 1
        return version + 1


def save_retry(shared: Path, root: str, tries: dict, due: dict) -> None:
    """Merge the retry accounts back (other version threads of the thread may record too): counts only grow; pending entries whose id changed this round are dropped; ⛔ never rewind one someone moved further."""
    with sysbot.txn(shared, COORD_FILE) as d:
        cur = d.setdefault(root, {})
        had = {k: int(v) for k, v in (cur.get("tries") or {}).items()}
        pending = dict(cur.get("retry_due") or {})
        for k, n in tries.items():
            if n > had.get(k, 0):
                pending.pop(k, None)
        pending.update({k: v for k, v in due.items() if tries.get(k, 0) >= had.get(k, 0)})
        cur["tries"] = {**had, **{k: max(n, had.get(k, 0)) for k, n in tries.items()}}
        cur["retry_due"] = pending


def finish_plan(shared: Path, root: str, version: int) -> None:
    """This plan version's filing is done → remove it; the version is compared under the write lock, ⛔ leave a newer plan alone if he changed it meanwhile (same text also counts as new)."""
    with sysbot.txn(shared, COORD_FILE) as d:
        cur = d.get(root) or {}
        if int(cur.get("version") or 0) == version and cur.get("plan"):
            cur.update(_PLAN_DELIVERY, plan=None, confirmed=True, version=version + 1)


def set_plan(shared: Path, root: str, plan: dict | None, how: str = "revise", **kw) -> int:
    """Replace / remove this thread's plan: record the new version, finish the old version's confirmation thread per how (revise / cancel) → new version."""
    from feishu_bot import coordplanflow as CPF
    old = _read(shared).get(root) or {}
    _remember(shared, root, plan=plan, **kw)
    if old.get("plan"):
        CPF.retire(shared, root, int(old.get("version") or 0), old["plan"], how)
    return int(_read(shared)[root]["version"])


def direct_words(t: str) -> str:
    """Strip politeness and final particles; what remains must be the command as a whole sentence."""
    return re.sub(r"^(?:(?:请|帮我|先)\s*)+", "", t).rstrip("。!！吧 ")


def _plan_dump(p: AN.Plan) -> dict:
    return {"conclusion": p.conclusion, "what_happened": p.what_happened, "todo": p.todo, "evidence": p.evidence,
            "proposals": [vars(x) for x in p.proposals]}


def _plan_load(d: dict) -> AN.Plan:
    return AN.Plan(d["conclusion"], d.get("what_happened", ""), d.get("todo", "不用你做"), d.get("evidence", ""),
                   [AN.Proposal(**x) for x in d.get("proposals", [])])


def _refs(text: str, shared: Path, root: str, *, parent=None, strict=False, seen=lambda shown: False) -> list[str] | str:
    """"1, 2, 3" -> backlog ids from the last list; explicit ids are taken as is. Returns ids, or a hint for the owner (str).
    strict: indices only refer to the latest list in this thread that was delivered and read back. parent = the message
    explicitly replied to (`bot.reply_anchor`; empty when just talking in the thread): replied to the list -> accepted;
    no reply target -> the list must have been delivered before this message (`seen`, same as `bot.seen_before`)."""
    m = IDS_RE.match(text)
    if m:
        return ops.GB_RE.findall(m.group(1))
    m = NUMS_RE.match(text)
    if not m:
        return []
    d = _read(shared)
    current = d.get(root) or {}
    shown = current.get("listed_reply_mids") or ()
    # No reply target and a coordinator plan (which also has items 1, 2, 3) appeared later in the thread -> ambiguous;
    # never queue from the old list.
    if strict and not (parent in shown if parent else shown and not current.get("plan")
                       and seen(current.get("listed_shown_ts"))):
        return "请直接回复最新排期列表，或写明排期号再入队。"
    listed = current.get("listed") or ([] if strict else d.get("_last_listed") or [])
    if not listed:
        return "我这边没有刚列过的排期序号,先说「看看排期」,再按序号告诉我派哪几条。"
    nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
    bad = [n for n in nums if not 1 <= n <= len(listed)]
    if bad:
        return f"序号 {bad} 超出了刚才的列表(1–{len(listed)}),没派。"
    return [listed[n - 1] for n in nums]


def _enqueue_reply(res: dict, out) -> str:
    if out.status in ("unknown", "running"):
        return f"入队结果不明({out.status}),可能已经生效,我不会重跑。请说「派活状态」看队列确认。"
    if out.status != "succeeded":
        return f"没入队成功({out.status}):{out.message}。队列没有改动,可再说一次。"
    q, sk = res.get("queued") or [], res.get("skipped") or {}
    parts = []
    if q:
        parts.append(f"已入队并读回确认:{'、'.join(q)}(已置为可自动派)。")
    parts += [f"{i} 没入队:{why}。" for i, why in sk.items()]
    return " ".join(parts) or "没有可入队的。"


def handle(shared: Path, root: str, mid: str, actor_id: str, text: str, **kw) -> str | None:
    """-> reply text; not a coordinator message / wrong identity -> None (back to the normal flow). A redelivered message
    (reply was not sent) returns the previous reply verbatim, so an already-handled confirmation never falls into the
    normal "fix" flow and creates a second item."""
    if actor_id == APPROVER:
        prev = (_read(shared).get("_replies") or {}).get(mid)
        if prev is not None:
            return prev
    out = _handle(shared, root, mid, actor_id, text, **kw)
    if out is not None and actor_id == APPROVER:
        with sysbot.txn(shared, COORD_FILE) as d:
            r = d.setdefault("_replies", {})
            r[mid] = out
            for k in list(r)[:-50]:
                r.pop(k, None)
    return out


def _handle(shared: Path, root: str, mid: str, actor_id: str, text: str, *, ex, kind: str, sender: str, bl_factory,
           ctx_fn=lambda: "", dispatch_text=lambda: "", analyze=None, action=None, strict_writes=False, parent=None,
           seen=lambda shown: False) -> str | None:
    """One message runs once through graph `coord-turn` (`coordflow.py`). → reply text; not a coordinator message / wrong identity → None (back to the normal flow)."""
    from feishu_bot import coordflow      # the node module imports this one back, ⛔ not at module top (circular import)
    return coordflow.run(coordflow.Ctx(
        shared, root, mid, actor_id, text, ex=ex, kind=kind, sender=sender, bl_factory=bl_factory, ctx_fn=ctx_fn,
        dispatch_text=dispatch_text, analyze=analyze, action=action, strict_writes=strict_writes, parent=parent, seen=seen))


def reply_delivered(shared: Path, root: str, source: str, replies: list[str], *, at: float | None = None) -> None:
    """After a plan / numbered list is delivered and read back chunk by chunk, record the message ids and time `at` (bot
    clock): a confirmation without a reply target only counts if it arrived after that."""
    with sysbot.txn(shared, COORD_FILE) as data:
        current = data.get(root) or {}
        if current.get("plan") and current.get("plan_mid") == source:
            current.update(plan_reply_mid=replies[0], plan_reply_mids=replies, plan_shown_ts=at)
        if current.get("listed_mid") == source:
            current.update(listed_reply_mids=replies, listed_shown_ts=at)


def confirm(shared: Path, root: str, mid: str, plan: AN.Plan, *, ex, kind: str, sender: str, question: str, bl_factory) -> str:
    """Owner confirmed → graph `coord-plan` (`coordplanflow.py`) resumes on the current version's thread: create items one by one (owner's words + evidence)
    → read back → enqueue → receipt. The dedup tag carries the plan identity (a replaced plan in the same thread yields new items); proposals needing
    authorization become manual items and are not queued; if any step fails the plan is kept and another confirmation completes it (dedup by tag,
    stable request ids, nothing duplicated).
    Request ids are counted per **step**: the executor replays even failed receipts for the same id, so only a step that clearly failed before any
    side effect (RETRYABLE) gets a new id next time; unknown / running steps keep the old id and the executor only replays, never re-runs.
    "Next time" = the next *different* confirmation message: failed is only recorded in `retry_due` (step -> that message id) and the new id waits
    for a new message; a redelivered message (process crashed before caching the reply) keeps the id and only replays -- never auto-retry on the owner's behalf."""
    from feishu_bot import coordplanflow as CPF
    return CPF.dispatch(CPF.Deps(shared, root, ex=ex, kind=kind, sender=sender, bl_factory=bl_factory, plan=plan,
                                 question=question), mid)


def reg_progress(shared: Path, root: str, item_id: str, title: str) -> None:
    with sysbot.txn(shared) as d:
        d.setdefault(f"{root}#{item_id}", {"backlog_id": item_id, "src_mid": root, "status": "scheduled", "title": title, "coord": True})


def dispatch_digest(bl) -> str:
    """One-line dispatch status for the analysis model prompt (Chinese, like the prompt); says so if unreadable."""
    try:
        d = ops.dispatch_status(bl)
    except Exception as e:  # noqa: BLE001
        return f"(读不到派活状态:{type(e).__name__})"
    return (f"派活器{'在跑' if d['running'] else '没在跑'};暂停={d['paused']};当前={d['current'] or '无'} {d['current_title']};"
            f"队列 {d['queue_len']} 条;卡住={d['blocked']};最近={d['recent']}")
