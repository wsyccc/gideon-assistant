# -*- coding: utf-8 -*-
# Intent regexes below match the family's Chinese chat (Chinese by design); bot replies are Chinese too.
"""Coordinator entry point of the system bot. When the owner DMs the system bot or, in any system thread, says things like
"show the backlog / dispatch 1, 2, 3 / pause auto-dispatch / why xxx", **code** recognizes the intent, calls the
executor-registered backlog.* / queue.* / dispatch.status capabilities, reads back, then replies. No chat model involved.
- Other "why / what happened" questions (devices, network, check-ins...) are NOT intercepted: return None and let the
  investigation chain Qwen -> Codex -> Claude handle them (`sysagent.py`).

- "Why" questions that name the backlog / dispatch / queue / an item id (`COORD_TOPIC_RE`) -> strong-model root-cause
  analysis (`coord.analyze`, Codex -> Claude) producing "root cause + planned fix + items to create". It **only replies
  with a plan and creates nothing**; the plan is stored as pending confirmation.
- Items are created (with the owner's words and evidence) and queued at the planned position only when the owner
  confirms ("dispatch it / write it to the backlog / auto-dispatch"); a change request regenerates the plan and asks
  again; "never mind" discards it.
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
QUEUE_TARGET = r"(?:自动派(?:活|单)?|派活|派单|队列)"
DIRECT_PAUSE_RE = re.compile(rf"(?:暂停|先停|停止|停掉|别|不要)\s*(?:一下\s*)?{QUEUE_TARGET}(?:一下)?")
DIRECT_RESUME_RE = re.compile(rf"(?:继续派|(?:恢复|继续|重新开始|重新开|开启|打开)\s*{QUEUE_TARGET})")
LIST_RE = re.compile(r"(看看|看下|看一下|看一眼|查看|列出|给我看|有哪些|现在).{0,6}排期|^排期(列表|情况)?$|排期.{0,3}(情况|怎么样|有啥|有什么)")
STATUS_RE = re.compile(r"派活(状态|进度|情况)|派到哪|队列(状态|里|情况)|在派什么|dispatch\s*status|做到哪")
WHY_RE = re.compile(r"为啥|为什么|怎么回事|什么原因|咋回事|怎么又|咋又")
NUMS_RE = re.compile(r"^\s*(?:把)?\s*(\d+(?:\s*[、,，和及]\s*\d+)*)\s*(?:号|条|个)?\s*(?:都|全都|全部)?\s*(?:去|给我|帮我)?\s*(?:派|入队|排上)(?:了|吧|掉|下去)?\s*$")
IDS_RE = re.compile(r"^\s*(?:把|帮我)?\s*((?:bl-[0-9a-f]{8}[\s、,，和及]*)+)(?:都|全部)?\s*(?:去|给我)?\s*(?:派|入队|排上)(?:了|吧|掉|下去)?\s*$")
AFTER_RE = re.compile(r"(bl-[0-9a-f]{8}).{0,8}(?:插|放|排)到?\s*(bl-[0-9a-f]{8})\s*(?:之)?后")
FRONT_RE = re.compile(r"(bl-[0-9a-f]{8}).{0,8}(?:插|放|排)到?(?:最前|队首|最前面|第一)")
#: The coordinator only analyzes "why" in these topics: backlog / dispatch / queue / item ids (a question about a desktop PC
#: was once intercepted here and could not be answered from the backlog alone).
COORD_TOPIC_RE = re.compile(r"bl-[0-9a-f]{8}|排期|派活|派单|自动派|队列|单号|建单|(这|那|哪|第.)(一)?(单|张单)|dispatch", re.I)
CONFIRM_RE = re.compile(r"^(对|好的?|行|可以|没问题|嗯)?(就这样)?(写到排期|写进排期|写排期|派吧|自动派|派|做吧?|写吧|可以|就这样|按这个来)(吧|了|的)?$|^(对|好的?|行|可以|没问题)(的|吧)?$")
CANCEL_RE = re.compile(r"^(算了|不用了|先不|不修了?|取消|不做了?|不派了?)(吧|了)?$")


NEG_RE = re.compile(r"(不要|别|不用|不必|先别)(再)?.{0,4}(暂停|先停|停)|(不要|(?<![特差分区辨识])别|不用|不必|先别)[^,，。;；!！]*(插|放到|排到|恢复|继续)")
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
    if "plan" in kw:
        kw = {**_PLAN_DELIVERY, **kw}
    if "listed" in kw:
        kw = {**_LIST_DELIVERY, **kw}
    with sysbot.txn(shared, COORD_FILE) as d:
        d.setdefault(root, {}).update(kw)
        if "listed" in kw:
            d["_last_listed"] = kw["listed"]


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
    """-> reply text; not a coordinator message / wrong identity -> None (back to the normal flow)."""
    if actor_id != APPROVER:
        return None
    t = (text or "").strip()
    n = sysbot.norm(t)
    st = _read(shared).get(root) or {}
    plan_d = st.get("plan")
    legacy = action is None
    if plan_d and (CANCEL_RE.match(n) if legacy else action == "cancel" and CANCEL_RE.fullmatch(n)):
        _remember(shared, root, plan=None)
        return "好,这个方案作废了,没建任何单。"
    if not plan_d and st.get("confirmed") and (action == "confirm" or sysbot.is_fix(t) or sysbot.is_do(t)):
        return "这个话题的方案已经建单入队了,不会重复建;要看进展说「派活状态」。"      # Never return None: it would fall into the "fix" flow and create another auto item.
    if plan_d and (CONFIRM_RE.match(n) or sysbot.is_do(t) or sysbot.is_fix(t) if legacy else
                   action == "confirm" and (sysbot.is_do(t) or sysbot.is_fix(t)
                                            or n in {"派吧", "就这样派吧", "写进排期", "写到排期"})):
        return confirm(shared, root, mid, _plan_load(plan_d), ex=ex, kind=kind, sender=sender, question=st.get("question") or "", bl_factory=bl_factory)
    # Only "why" questions naming backlog / dispatch / queue / item ids get coordinator analysis (plan only, no items).
    # Every other "why" goes to the investigation chain (which has evidence tools), even in notification threads: the
    # coordinator only sees thread text + backlog + queue and could only answer "cannot tell" for device/network issues.
    if legacy and WHY_RE.search(t):
        if not COORD_TOPIC_RE.search(t):
            return None
        return analysis(shared, root, mid, t, bl_factory(), ctx_fn(), dispatch_text(), analyze=analyze)
    asking = bool(QUESTION_RE.search(t) or NEG_RE.search(t))      # A question about state ("is auto-dispatch resumed?") is never executed as a command.
    # On the new path the model picks tools, but the owner's words must still authorize the queue write.
    direct = re.sub(r"^(?:(?:请|帮我|先)\s*)+", "", t).rstrip("。！!吧 ")
    pause = (PAUSE_RE.search(t) if legacy and not strict_writes
             else (legacy or action == "pause") and DIRECT_PAUSE_RE.fullmatch(direct))
    resume = (RESUME_RE.search(t) if legacy and not strict_writes
              else (legacy or action == "resume") and DIRECT_RESUME_RE.fullmatch(direct))
    if not asking and pause:
        out, _ = _run(ex, "queue.pause", {}, kind, sender, _rid(mid, "pause"))
        return ("已暂停自动派(读回确认:暂停中)。正在做的那条做完为止,新的不会再起。说「恢复自动派」继续。"
                if out.status == "succeeded" else f"暂停没成功({out.status}):{out.message}")
    if not asking and resume:
        out, _ = _run(ex, "queue.resume", {}, kind, sender, _rid(mid, "resume"))
        return "已恢复自动派(读回确认:没有暂停)。" if out.status == "succeeded" else f"恢复没成功({out.status}):{out.message}"
    m = None if asking else AFTER_RE.search(t) if legacy else AFTER_RE.fullmatch(direct) if action == "after" else None
    if m:
        out, res = _run(ex, "queue.insert_after", {"ids": m.group(1), "after": m.group(2)}, kind, sender, _rid(mid, "after"))
        return _enqueue_reply(res, out)
    m = None if asking else FRONT_RE.search(t) if legacy else FRONT_RE.fullmatch(direct) if action == "front" else None
    if m:
        out, res = _run(ex, "queue.insert_after", {"ids": m.group(1), "after": ops.FRONT}, kind, sender, _rid(mid, "front"))
        return _enqueue_reply(res, out)
    refs = _refs(t, shared, root, parent=parent, strict=strict_writes, seen=seen) if legacy or action == "add" else []
    if isinstance(refs, str):
        return refs
    if refs:
        out, res = _run(ex, "queue.add", {"ids": " ".join(refs)}, kind, sender, _rid(mid, "add"))
        return _enqueue_reply(res, out)
    if LIST_RE.search(t) if legacy else action == "list":
        out, res = _run(ex, "backlog.list", {}, kind, sender)
        if out.status != "succeeded":
            return f"读不到排期库({out.status}):{out.message}"
        if strict_writes:
            lines = [line for line in str(res.get("text") or "").splitlines() if re.match(r"^\d+\. bl-", line)][:5]
            _remember(shared, root, listed=(res.get("ids") or [])[:len(lines)], listed_mid=mid, listed_reply_mids=[])
            body = "\n".join(lines) or "没有在办的排期。"
            return (f"结论:在办排期共 {res.get('total')} 条，这里列前 {len(lines)} 条。\n发生了什么:\n{body}\n"
                    "要你做什么:回复此列表说「1 去派吧」，也可以直接写排期号。")
        _remember(shared, root, listed=res.get("ids") or [])
        return f"在办排期(共 {res.get('total')} 条,按优先级分组;说「1、2、3 去派吧」就按序号入队):\n{res.get('text')}"
    if STATUS_RE.search(t) if legacy else action == "status":
        out, res = _run(ex, "dispatch.status", {}, kind, sender)
        qo, q = _run(ex, "queue.status", {}, kind, sender)
        if out.status != "succeeded":
            return f"读不到派活状态({out.status}):{out.message}"
        cur = f"正在做 {res['current']}「{res['current_title']}」" if res.get("current") else "现在没有在做的"
        order = q.get("order") or [] if qo.status == "succeeded" else []
        qs = "、".join(r["id"] for r in order[:8]) or "空"
        return (f"派活器{'在跑' if res.get('running') else '没在跑'}{',已暂停自动派' if res.get('paused') else ''};{cur}。\n"
                f"队列({res.get('queue_len')} 条):{qs}。" + (f"\n卡住的:{'、'.join(res['blocked'])}" if res.get("blocked") else ""))
    if action == "analyze" or (legacy and plan_d and not (
        QUESTION_RE.search(t) and not COORD_TOPIC_RE.search(t) and not re.search(r"方案|这几|那几", t)
    )):
        # Pending plan + something else = a change request: regenerate the plan and ask again; questions unrelated to
        # the plan go to the investigation chain.
        return analysis(shared, root, mid, t, bl_factory(), ctx_fn(), dispatch_text(),
                        prior=_plan_load(plan_d) if plan_d else None, revision=t if plan_d else "", analyze=analyze)
    return None


def analysis(shared: Path, root: str, mid: str, question: str, bl, ctx_text: str, dispatch_text: str, *, prior=None,
             revision: str = "", analyze=None) -> str:
    """Produce a plan and store it as pending (never creates or queues items). If analysis fails, say so; never invent."""
    try:
        plan = (analyze or AN.analyze)(question, ctx_text, bl, dispatch_text, prior=prior, revision=revision)
    except Exception as e:  # noqa: BLE001 -- the analysis itself failed: report it honestly, create nothing
        _remember(shared, root, plan=None)      # Analysis failed: discard the old plan so a confirmation cannot run the version the owner wanted changed
        return f"这次没分析成({type(e).__name__}),没建任何单。你可以再问一次。"
    if plan is None:
        _remember(shared, root, plan=None)
        return "强模型这次都没给出可用的分析(Codex、Claude 都没成),我不编结论,也没建任何单。稍后再问我一次。"
    orig = _read(shared).get(root, {}).get("question") if prior else None
    _remember(shared, root, plan=_plan_dump(plan) if plan.proposals else None, question=orig or question, plan_mid=mid)
    return AN.render(plan)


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
    """Owner confirmed -> code creates the items (owner's words + evidence), queues them and reads back. The dedup tag
    carries the plan identity (a replaced plan in the same thread yields new items). Proposals needing authorization are
    created as manual items and not queued. If any step fails, the plan is kept and another confirmation completes it
    (creation dedups by tag and request ids are stable, so nothing is duplicated).
    Request ids are counted per **step**: the executor replays even failed receipts for the same id, so only a step that
    clearly failed before any side effect (RETRYABLE) gets a new id next time; unknown / running steps keep the old id and
    the executor only replays, never re-runs. "Next time" = the next *different* confirmation message: failed is only
    recorded in `retry_due` (step -> that message id) and the new id waits for a new message; a redelivered message
    (process crashed before caching the reply) keeps the id and only replays -- never auto-retry on the owner's behalf."""
    bl = bl_factory()
    st = _read(shared).get(root) or {}
    # Count from 0, never from the old thread-wide `attempt`: it is not per plan, so starting from it would skip ids the
    # plan never used and re-run unknown writes under new ids. Walking from 0 and only skipping failed receipts is safe.
    tries = {k: int(v) for k, v in (st.get("tries") or {}).items()}
    due = {k: str(v) for k, v in (st.get("retry_due") or {}).items()}
    for k in [k for k, at in due.items() if at != mid]:
        tries[k] = tries.get(k, 0) + 1
        del due[k]
    pid = hashlib.sha256(json.dumps(_plan_dump(plan), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]

    def rid(key: str) -> str:                          # Counted per (plan identity + step): switching plans back and forth never lets one plan's failures affect another
        return _rid(f"{root}|{pid}|{tries.get(f'{pid}#{key}', 0)}", key)

    def settle(key: str, out) -> None:
        if out.status in RETRYABLE:
            due[f"{pid}#{key}"] = mid
    lines, created, clean = [], [], True
    for n, p in enumerate(plan.proposals, 1):
        tag = f"协调方案 {root}#{pid}#{n}"      # Dedup marker (kept verbatim: existing backlog items are matched by it).
        notes = (f"{tag}(Gideon system-bot coordinator). Owner's words:{question[:200]}。"
                 f" Root cause: {plan.conclusion[:300]}. Evidence: {plan.evidence[:400]}")
        why = ops.risky_text(" ".join([p.title, *p.acceptance, notes]))      # Owner's words / evidence in notes count too (queue.add checks notes; same rule both sides)
        it = next((x for x in bl.items() if tag in (x.notes or "")), None)
        if it is None:
            out, res = _run(ex, "backlog.add", {"title": p.title, "kind": p.kind, "priority": p.priority,
                                                "acceptance": "; ".join(p.acceptance), "notes": notes, "auto": False},
                            kind, sender, rid(f"add{n}"))
            settle(f"add{n}", out)
            if out.status != "succeeded" or not res.get("id"):
                lines.append(f"{n}. 「{p.title}」建单没成功({out.status}),没入队;其余照常。")
                clean = False
                continue
            iid = res["id"]
        else:
            iid = it.id
        created.append((iid, p, why))
        reg_progress(shared, root, iid, p.title)
        lines.append(f"{n}. {iid}「{p.title}」")
    for iid, p, why in created:
        if why:
            lines.append(f"  {iid}:涉及「{why}」,要你先授权,已建单但没入队、没设自动派。")
            continue
        cap = "queue.add" if p.queue == "end" else "queue.insert_after"
        args = {"ids": iid} if p.queue == "end" else {"ids": iid, "after": ops.FRONT if p.queue == "front" else p.queue[6:]}
        out, res = _run(ex, cap, args, kind, sender, rid(f"q{iid}"))
        settle(f"q{iid}", out)
        lines.append(f"  {iid}:" + _enqueue_reply(res, out))
        if out.status != "succeeded":
            clean = False
    _remember(shared, root, tries=tries, retry_due=due)
    if not created:
        return "一条都没建成,方案还留着,你再回一次「就这样派吧」可重试。\n" + "\n".join(lines)
    if clean:
        _remember(shared, root, plan=None, confirmed=True)
        tail = "每条做完或卡住我会在这个话题里回。"
    else:
        tail = "有一步没成,方案还留着:再回一次「就这样派吧」补齐(已建的单不会重复)。"
    return "已按方案建单并处理队列(都读回过):\n" + "\n".join(lines) + "\n" + tail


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
