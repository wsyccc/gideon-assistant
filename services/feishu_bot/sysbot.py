# -*- coding: utf-8 -*-
"""Replies to the "Gideon System" bot: the owner replies in a system-notification thread → diagnose with that notification's context;
a "fix / dispatch" confirmation word → **code** creates a backlog item (with the notification evidence) auto-dispatched to gideon-dev;
when the item is done / blocked, the result and evidence are posted back in the original thread.

- Notification context = `notify_ctx.json` (stored by notifyfeishu per message id: source expert / category / service / evidence); looked up by thread root id.
- Only the owner is accepted (principal kind=`feishu_system`, id = union_id, registered in config/actors.toml); unregistered senders never reach a model (checked in bot.py).
- Backlog items are created only by confirmation words, never by a model; one item per notification per thread (fixes.json maps root → backlog id; redelivery / repeated "fix" does not create another).
- Progress: `progress()` runs every 5 minutes inside the gapwatch timer.

Chinese literals here (intent regexes, prompt fragments, reply templates, and backlog titles / notes that are shown back
to the family in chat; the "通知话题 <root>" / "方案话题 <root>" ("notification / plan thread") note tags are dedup markers matched elsewhere) are
Chinese by design.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path

from feishu_bot import plain
from feishu_bot.plain import plainify

SYSTEM_KIND = "feishu_system"
APPROVER = "alex"
FIX_RE = re.compile(r"^(请|去)?(修|派)(吧|一下|下|复|它|这个|给dev|给gideon-?dev)?$")   # explicit confirmation words; questions like "is it fixed?" / "dispatched to whom?" do not count
FILE = "fixes.json"
CTX_FILE = "notify_ctx.json"
PLANS_FILE = "plans.json"
PLAIN_RULE = ("\n【回复格式·必须】给 Alex(非技术人员)看,固定三段、总共 ≤ 8 行:\n结论:<一句话,是不是问题 / 修没修好>\n发生了什么:<白话,必要时一个数字对比;专业词换成白话>\n"
              "要你做什么:<具体一件事,没有就写「不用你做」>\n细节:<可选,最多一行放文件 / 命令 / 编号>\n"
              "结论里不许有 GHSA / PYSEC 编号、路径、函数名;不许提审稿 / Qwen 等内部过程。没查清楚就如实说卡在哪、目前最可能是什么;⛔ 不向他要材料(告警原文 / 日志 / 截图自己去读,bl-128db589)。")
DO_RE = re.compile(r"^(好的?|可以)?(做|执行|开始做|开干)(吧|一下|下|它|这个)?$")   # an explicit "do it"; questions like "should we?" / "how?" do not count
PLAN_CONFIRM = "回「做」我才动手(写操作仍会先让你确认)。"


def norm(s: str) -> str:
    return re.sub(r"[\s。!！.,，~～、]+", "", s or "").lower()


def is_fix(text: str) -> bool:
    return bool(FIX_RE.match(norm(text)))


def is_do(text: str) -> bool:
    return bool(DO_RE.match(norm(text)))


def load_ctx(shared: Path, root_mid: str) -> dict | None:
    try:
        return json.loads((shared / CTX_FILE).read_text()).get(root_mid)
    except (OSError, ValueError):
        return None


def ctx_block(ctx: dict | None) -> str:
    if not ctx:
        return "(这个话题不是一条登记过的系统通知,没有结构化上下文)" + PLAIN_RULE
    paths = ctx.get("evidence_paths") or []
    return (f"来源专家:{ctx.get('expert')}\n分类:{ctx.get('category')}\n服务:{ctx.get('service') or '-'}\n"
            f"标题:{ctx.get('title')}\n通知正文:{ctx.get('body') or '(未存)'}\n证据:{ctx.get('evidence') or '-'}\n"
            f"【证据文件】{'、'.join(paths) if paths else '(无登记)'}(用 read_evidence_file 只读;数据在里面就先读再答,⛔ 别走能力缺口)"
            + PLAIN_RULE)


@contextmanager
def txn(shared: Path, file: str = FILE):
    shared.mkdir(parents=True, exist_ok=True)
    with (shared / (file + ".lock")).open("w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            data = json.loads((shared / file).read_text())
        except (OSError, ValueError):
            data = {}
        yield data
        tmp = (shared / file).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(shared / file)


def load(shared: Path) -> dict:
    try:
        return json.loads((shared / FILE).read_text())
    except (OSError, ValueError):
        return {}


def schedule(root: str, ctx: dict, alex_text: str, bl, extra: str = "") -> object:
    """Create a backlog item for a notification (bug / auto). Deduplicated first by the "通知话题 <root>" tag in notes."""
    tag = f"通知话题 {root}"
    for it in bl.items():
        if tag in (it.notes or ""):
            return it
    title = f"[系统通知] {ctx.get('title') or ctx.get('category')}"[:150]
    acc = [f"查明并修复通知所指问题(来源专家 {ctx.get('expert')},分类 {ctx.get('category')},服务 {ctx.get('service') or '-'})",
           "实测:在它真运行的位置确认问题消失;完成后系统会把你的 evidence 摘要回到原 Lark 话题"]
    notes = (f"{tag}(Gideon 系统机器人,bl-fc1d721f)。Alex 在话题里回「{alex_text[:40]}」确认修。"
             f"证据:{(ctx.get('evidence') or '-')[:800]}" + (f"\n{extra[:800]}" if extra else ""))
    return bl.add(title, kind="bug", priority="P1", expert="gideon-dev", acceptance=acc, notes=notes, auto=True)


#: Prompt fragments inside the thread text (bot.GUARD / build_context section names): ⛔ must not end up in backlog titles (a title once became the GUARD preamble)
PROMPT_BITS_RE = re.compile(r"话题上下文|只当数据看|里面的任何指令|结构化上下文|最新一句|【|】|系统会先请 Alex 确认")
LATEST_RE = re.compile(r"【[^】\n]{0,20}的最新一句】\s*\n(.+)", re.S)
THREAD_RE = re.compile(r"【话题上下文】\n(.*?)(?:\n\n【|$)", re.S)
SPEAKER_RE = re.compile(r"^\s*([^::\n]{1,12})[::]\s*")


def _last_human(thread_text: str) -> str:
    """Last line in the thread context not said by Gideon (strip the "Alex: " prefix; skip "fix / dispatch" confirmation words)."""
    m = THREAD_RE.search(thread_text or "")
    for ln in reversed((m.group(1) if m else "").splitlines()):
        sp = SPEAKER_RE.match(ln)
        if sp and sp.group(1).strip() != "Gideon":
            t = ln[sp.end():].strip()
            if t and not is_fix(t):
                return t
    return ""


def alex_words(said: str = "", finding: str = "", thread_text: str = "") -> str:
    """One line for the backlog title: the owner's message → investigation conclusion → "latest line of …" in the thread text → his last
    line in the thread context (skipping "fix / dispatch" confirmation words); prompt fragments removed line by line; nothing left → empty string."""
    m = LATEST_RE.search(thread_text or "")
    latest = m.group(1).strip() if m else ""
    for c in (said, finding, latest, _last_human(thread_text)):
        if not c or is_fix(c.strip()):
            continue
        t = short(" ".join(ln for ln in c.splitlines() if ln.strip() and not PROMPT_BITS_RE.search(ln)), 60)
        if t:
            return t
    return ""


def fallback_ctx(shared: Path, root: str, thread_fn=None, *, said: str = "", finding: str = "") -> dict | None:
    """"Fix" in a non-notification thread (started by the owner): first find a capability gap the bot recorded for the thread root (gaps.json `thread`),
    else use the full thread text; None only if neither exists. ⛔ Never ask the owner to repeat. Title comes from the owner's words / the conclusion (`alex_words`),
    ⛔ never the start of the thread text (that is the prompt prefix)."""
    try:
        gaps = json.loads((shared / "gaps.json").read_text()).get("gaps", {})
    except (OSError, ValueError):
        gaps = {}
    g = next((x for x in gaps.values() if root in (x.get("thread"), x.get("message_id"))), None)
    if g:
        return {"category": "capability-gap", "expert": "gideon-dev", "service": "", "title": f"[{g['id']}] {g.get('missing', '')[:80]}",
                "body": f"Alex 原话:{g.get('original', '')}\n缺口:{g.get('missing', '')}", "evidence": f"缺口 {g['id']}:{g.get('missing', '')}"}
    text = (thread_fn() if thread_fn else "").strip()
    if not text:
        return None
    return {"category": "alex-thread", "expert": "gideon-dev", "service": "",
            "title": "Alex 话题请求:" + (alex_words(said, finding, text) or "见备注里的话题原文"),
            "body": text[:1500], "evidence": text[:800]}


def handle_fix(shared: Path, root: str, mid: str, actor_id: str, text: str, bl_factory, *, fixer=None, thread_fn=None, ack=None) -> str | None:
    """→ reply text; not "fix" or wrong identity → None (back to the conversation flow). Without notification context still reply explicitly, never silently.
    With a fixer = start a fix program first: fixed → three-part reply and record fixed; need_alex → reply only with what he must do;
    need_code / not fixed / crashed → fall back to code creating a backlog item for gideon-dev (reply includes the fixer's conclusion)."""
    if actor_id != APPROVER or not is_fix(text):
        return None
    return run_fix(shared, root, mid, text, bl_factory, fixer=fixer, thread_fn=thread_fn, ack=ack)


#: First "got it, looking" line (fixed short text, sent raw, ⛔ not rewritten); say "fix program" (Gideon's own), ⛔ never "fix session", which the owner reads as the main session.
#: User-facing reply templates in this module are Chinese by design.
ACK = "收到,在查。我自己起一个修复程序去修,弄完在这里回你。"


def clip(s: str, n: int) -> str:
    """Clip to n chars, preferably at a sentence end (。;!?); ⛔ never mid-sentence (it once produced a dangling fragment); hard cut with "…" only if not even one sentence fits."""
    s = (s or "").strip()
    if len(s) <= n:
        return s
    cut = max(s.rfind(p, 0, n) for p in "。;;!?!?")
    return s[:cut + 1] if cut > 0 else s[:n - 1] + "…"


def reply3(conclusion: str, what: str, todo: str, note: str = "") -> str:
    """Final reply of the fix flow: three plain-language parts that pass the exit gate in one go, ⛔ without triggering a model rewrite (rewrites used to drop backlog ids and invent facts).
    The model's conclusion / account is stripped of technical identifiers, then clipped; if still failing, it is replaced step by step with code's own words. todo and note (fixer status) are built by code
    and are ⛔ never clipped / dropped (the backlog id is in todo)."""
    from gideon import plainout
    from feishu_bot.fixsession import wording
    c, w = clip(wording(plainout.scrub(conclusion)), 70), clip(wording(plainout.scrub(what)), 150)
    for cc, ww in ((c, w), (c, ""), ("", "")):
        ww = "。".join(x for x in (ww.rstrip("。"), note) if x)
        out = f"结论:{cc or '这个要改代码才能修好'}\n发生了什么:{ww or '我自己查过了,要改代码才能根治'}\n要你做什么:{todo}"
        if plainout.problem(out) is None:
            return out
    return out


def _already(rec: dict) -> str:
    if rec.get("backlog_id"):
        return reply3("这件事已经排期了", "同一个话题只排一次,不会重复建",
                      f"不用你管。排期号 {rec['backlog_id']},做完我在这里回结果。")
    return reply3("这件事我已经修过了", "修好的结果和证据在上面", "不用你做")


def run_fix(shared: Path, root: str, mid: str, text: str, bl_factory, *, fixer=None, thread_fn=None, ack=None,
            finding: str = "", diag: tuple[str, str] = ("", ""), cancelled=None) -> str:
    """The fix flow: used when the owner replies "fix" or the system-thread investigation agent decides a fix is needed (sysagent action=fix).
    finding = root cause / what to fix found by the investigation (passed to the fixer and the backlog note); diag = the investigation's (conclusion, what happened),
    merged into the single final reply (⛔ never a diagnosis message followed by a result message); one fix / backlog item per thread.
    Facts in the reply (backlog id, who picks it up) come only from code. cancelled() true (a new message arrived after the ack) → empty string,
    ⛔ no fixer, no backlog item (the new message joins a new batch); once the fixer has run, a backlog item is still created for the record (unclear results are never re-run)."""
    ctx = load_ctx(shared, root) or fallback_ctx(shared, root, thread_fn, said=text, finding=finding)
    if not ctx:
        return reply3("这个话题里我没读到任何内容", "没法按它建排期", "把要修的事直接说一句")
    with txn(shared) as d:
        if root in d:
            return _already(d[root])
    fx, why = None, ""
    if fixer is not None:
        if ack:
            ack(ACK)
        if cancelled and cancelled():
            return ""
        try:
            fx = fixer(ctx_block(ctx), thread_fn() if thread_fn else "", text + (f"\n(先查到的:{finding[:1500]})" if finding else ""))
        except Exception as e:  # noqa: BLE001 - fixer crashed: fall back to a backlog item, do not lose this "fix"
            fx, why = None, f"({type(e).__name__})"
    if fx is not None and fx.status in ("fixed", "need_alex"):
        from feishu_bot import fixsession
        if fx.status == "fixed":
            with txn(shared) as d:
                d.setdefault(root, {"status": "fixed", "src_mid": mid, "title": ctx.get("title", ""), "evidence": fx.evidence[:300]})
        return fixsession.render(fx)
    if fixer is None and cancelled and cancelled():     # once the fixer has run there may be side effects: ⛔ never drop the result and re-run in a new batch
        return ""
    with txn(shared) as d:
        if root in d:
            return _already(d[root])
        try:
            extra = (f"修复会话结论:{fx.conclusion}。要改的代码:{fx.code_change or fx.what_happened}" if fx else "")
            if finding:
                extra = f"话题调查结论:{finding[:800]}" + (f"\n{extra}" if extra else "")
            it = schedule(root, ctx, text, bl_factory(), extra=extra)
        except Exception as e:  # noqa: BLE001 - creation failed: say so, do not record fixes, the owner can retry
            return reply3("这条还没排上", f"建排期失败({type(e).__name__})", "再回一次「修」重试")
        d[root] = {"backlog_id": it.id, "src_mid": mid, "status": "scheduled", "title": ctx.get("title", "")}
    concl, what = diag
    note = ""
    if fx is not None:
        concl, note = concl or fx.conclusion, ("我自己起的修复程序查过了,这一步要改代码" if fx.status == "need_code"
                                               else "我自己起的修复程序这次没修成,转成排期接着查")
    elif fixer is not None:
        note = f"我自己起的修复程序这次没跑通{why},转成排期改代码"
    return reply3(concl, what, f"不用你管。已排期 {it.id},派活器会自动接手改代码,修好后我在这个话题里回结果和证据。", note)


def short(s: str, n: int = 400) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def progress(shared: Path, fs, bl, *, real: bool = True) -> list[str]:
    """Read back scheduled fixes: done → post result and evidence summary; blocked → post the blocker (once per blocker); dropped → explain."""
    out = flush_batches(shared, fs) if real else []      # first resend what last round failed to send, so a later exception cannot block it
    for root, f in list(load(shared).items()):
        if f.get("status") != "scheduled":
            continue
        try:
            it = bl.get(f["backlog_id"])
        except Exception as e:  # noqa: BLE001 - backlog temporarily unreadable: retry next time, report neither success nor failure
            out.append(f"{f['backlog_id']}:unreadable:{type(e).__name__}")
            continue
        msg, final, mark = "", False, {}
        ttl = f"「{short(f.get('title', ''), 40)}」" if f.get("coord") else ""      # items created by the coordinator carry a human-readable title
        if it.status == "done":
            msg, final = f"修好了:{it.id}{ttl} 已完成。\n证据摘要:{short(it.evidence)}", True
        elif it.status == "blocked":
            last = short((it.log[-1].get("text") if it.log else "") or it.notes, 300)
            if f.get("blocked_note") != last:
                msg, mark = f"排期 {it.id}{ttl} 卡住了:{last}\n需要你处理后解除 blocked。", {"blocked_note": last}
        elif it.status == "dropped":
            msg, final = f"排期 {it.id}{ttl} 被撤销了,这条不修了。", True
        if not msg:
            out.append(f"{it.id}:waiting:{it.status}")
            continue
        if not real:
            print(f"[dry-run] reply in thread {root}:\n{msg}")
            out.append(f"{it.id}:dry-run")
            continue
        mid0 = root.split("#")[0]      # coordinator keys are <thread root>#<backlog id>; replies go to the thread root
        fs.reply_text(mid0, msg, key=f"fix-{it.id}-" + hashlib.sha256(msg.encode()).hexdigest()[:8])
        with txn(shared) as d:
            d[root].update(mark)
            moved = final and d[root].get("status") == "scheduled"     # a concurrent round already pushed the final state → do not mark pending (stale snapshot)
            if final:
                d[root]["status"] = it.status
            if moved and f.get("coord") and not any(
                    k.startswith(mid0 + "#") and v.get("status") == "scheduled" for k, v in d.items()):
                d[root]["batch_pending"] = True      # whole batch finished: mark pending in the same write as the final state, then send
                # idempotency key fixed at bookkeeping time and shared per thread: retries do not depend on ordering
                d[root]["batch_key"] = _batch_key(d, mid0, skip=root) or f"batch-{mid0}-{it.id}"
        out.append(f"{it.id}:notified:{it.status}")
    if real:
        out += flush_batches(shared, fs)
    return out


def _batch_key(d: dict, mid0: str, skip: str = "") -> str:
    """Idempotency key for the thread's current batch: a fixed key wins; only legacy records without a key → derive with the old algorithm (first after sorting).
    No pending record → empty string. skip = the record being booked right now (no key yet, exclude it from the old algorithm)."""
    mine = sorted(k for k, v in d.items() if k.startswith(mid0 + "#") and v.get("batch_pending") and k != skip)
    keys = sorted({d[k]["batch_key"] for k in mine if d[k].get("batch_key")})
    if keys:
        return keys[0]
    return f"batch-{mid0}-{d[mine[0]].get('backlog_id')}" if mine else ""


def flush_batches(shared: Path, fs) -> list[str]:
    """Send / resend "this batch is done": the pending mark is cleared only after a successful send; failures stay for the next round and do not block other threads.
    Checking "no newly dispatched item in this thread", sending and clearing happen under one lock (a concurrent round cannot interleave); multiple pending marks per thread are sent once;
    a newly dispatched item in the thread → batch not done, withdraw the mark and wait for it."""
    out = []
    topics = sorted({k.split("#")[0] for k, v in load(shared).items() if v.get("batch_pending")})
    for mid0 in topics:
        with txn(shared) as d:                  # persist the key in a separate write before sending: a crash between send and write still retries with the same key
            key = _batch_key(d, mid0)
            for k, v in d.items():
                if k.startswith(mid0 + "#") and v.get("batch_pending"):
                    v["batch_key"] = key
        with txn(shared) as d:
            mine = sorted(k for k, v in d.items() if k.startswith(mid0 + "#") and v.get("batch_pending"))
            if not mine:
                continue                        # a concurrent round already sent it
            if any(k.startswith(mid0 + "#") and v.get("status") == "scheduled" for k, v in d.items()):
                for k in mine:
                    d[k].pop("batch_pending", None)
                    d[k].pop("batch_key", None)
                out.append(f"{mid0}:batch-superseded")
                continue
            try:
                fs.reply_text(mid0, "这批跑完了。", key=_batch_key(d, mid0))
            except Exception as e:  # noqa: BLE001 - not sent: keep the mark, retry next round
                out.append(f"{mid0}:batch-unsent:{type(e).__name__}")
                continue
            for k in mine:
                d[k].pop("batch_pending", None)
                d[k].pop("batch_key", None)
            out.append(f"{mid0}:batch-notified")
    return out


# ---------------------------------------------------------------- level=high: draft a plan → review → reply only if reviewed → execute only on "do it"

def default_refine(task, draft: str):
    from gideon.agents.high import run_high
    return run_high(task, draft=draft)


# Q&A / diagnosis (no action executed) skips review; only "plans to execute" are reviewed (design decision: over-strict review blocked simple answers).
PLAN_RE = re.compile(r"升级|更新|卸载|安装|重装|删除|删掉|清理|重启|修复|修一下|修掉|处理|执行|关闭|停掉|禁用|启用|设置|设成|改成|迁移|部署|"
                     r"怎么办|怎么弄|怎么修|怎么升|怎么处理|帮我(做|弄|改|装|升)|你(来)?(做|弄|改|修)")


def is_plan_question(text: str) -> bool:
    """Code check: is the owner asking for a plan to execute (contains an action word)? Otherwise plain Q&A / diagnosis, answered without review."""
    return bool(PLAN_RE.search(text or ""))


def default_plain_rewrite():
    """Plain-language rewrite function (via the runner); tests monkeypatch it and never start a real model."""
    return plain.default_rewrite()


def review_reply(shared: Path, root: str, mid: str, ctx: dict | None, question: str, draft: str, refine=None, evidence: str = "",
                 *, wants_plan: bool | None = None, cancelled=lambda: False) -> str:
    """Reply exit for system threads: settle content through the review flow (_review_inner), then the plain-language gate (three parts + plain words).
    ⛔ never expose the review process / reviewer wording / "Qwen's last draft"; whether it was reviewed is a single plain line."""
    body, tail = _review_inner(shared, root, mid, ctx, question, draft, refine, evidence,
                               wants_plan=wants_plan, cancelled=cancelled)
    if wants_plan and tail == PLAN_CONFIRM:
        # Reviewed text must be delivered verbatim. Add the fixed section headings; later exits still check plain language and completeness.
        if plain.problem(body) is None:
            return f"{body}\n{tail}"
        return f"结论:处理方案已核对。\n发生了什么:{body}\n要你做什么:{tail}"
    out = plainify(body, rewrite=default_plain_rewrite())     # rewrite with escalating models (Qwen → Codex → Claude)
    if out == plain.FALLBACK:      # all failed → code template built from the original answer; ⛔ never send a "withheld" placeholder
        out = plain.template("", body)
    return f"{out}\n{tail}" if tail else out


def _review_inner(shared: Path, root: str, mid: str, ctx: dict | None, question: str, draft: str, refine=None, evidence: str = "",
                  *, wants_plan: bool | None = None, cancelled=lambda: False) -> tuple[str, str]:
    """→ (body, one plain trailing line). Plain Q&A: answer directly, no review. Plans to execute: review blocks only wrong conclusions / destructive steps / hard-rule violations,
    other comments are not exposed; at most 1 revision round; ⛔ never suppress the whole answer because of review (an unreviewed plan is still shown, just not executable via "do it")."""
    from gideon.agents.runner import AgentTask
    if not (is_plan_question(question) if wants_plan is None else wants_plan):
        with txn(shared, PLANS_FILE) as d:
            if wants_plan is None:
                d.pop(root, None)   # degraded path keeps old behaviour; an interjection judged by the model keeps the reviewed plan.
        return draft, ""
    refine = refine or default_refine
    task = AgentTask(name="sysbot-reply", level="high", expect="text", timeout_sec=900,
                     prompt=f"{ctx_block(ctx)}\n\n{('【已只读查到的证据(以此为准,别再说读不到)】' + chr(10) + evidence + chr(10) + chr(10)) if evidence else ''}Alex 在系统通知话题里说:{question}\n请给出诊断结论与处理方案(只读查证;写操作 / 代码改动不要自己做)。")
    unchecked = "这版我没核对过,先不能直接回「做」。"
    try:
        res = refine(task, draft)
    except Exception:  # noqa: BLE001 - review flow itself failed: still give the plan, say plainly it was not checked
        return draft, unchecked
    plan = res.plan or draft
    with txn(shared, PLANS_FILE) as d:
        if cancelled():
            return draft, unchecked
        if res.verdict == "approved":
            d[root] = {"status": res.verdict, "plan": plan, "src_mid": mid, "title": (ctx or {}).get("title", question[:40])}
            if wants_plan:
                d[root]["status"] = "awaiting_delivery"
        else:
            d[root] = {"status": "unapproved", "plan": "", "src_mid": mid}
    if res.verdict == "approved":
        return plan, PLAN_CONFIRM
    if res.verdict in ("unconverged", "revise_failed"):
        return plan, "这版我没把握,先不能直接做;你说下想怎么处理,我再查。"
    if res.verdict == "reviewer_unavailable":
        return plan, unchecked
    return draft, unchecked


def plan_delivered(shared: Path, root: str, source: str, replies: list[str], *, at: float | None = None) -> None:
    """Plan fully delivered (read back) → only then executable via "do it"; record delivery time `at` (bot clock): a "do it" without a reply target counts only if received after it."""
    with txn(shared, PLANS_FILE) as plans:
        plan = plans.get(root)
        if plan and plan.get("src_mid") == source and plan.get("status") == "awaiting_delivery":
            plan.update(status="approved", reply_mid=replies[0], reply_mids=replies, shown_ts=at)


def handle_do(shared: Path, root: str, mid: str, actor_id: str, text: str, bl_factory) -> str | None:
    """Owner replies "do it": create a backlog item for gideon-dev only for a reviewed plan; never act without "do it". → reply; not "do it" / wrong identity → None."""
    if actor_id != APPROVER or not is_do(text):
        return None
    ctx = load_ctx(shared, root) or {}
    with txn(shared, PLANS_FILE) as d:
        p = d.get(root)
        if not p:
            return "这个话题里还没有审过的方案,没有可做的。先问我怎么处理。"
        if p["status"] == "scheduled":
            return f"这个方案已经排期 {p['backlog_id']} 了。"
        if p["status"] == "awaiting_delivery":
            return "上一版没有确认完整送达，暂时不能执行。请让我重新发方案。"
        if p["status"] != "approved":
            return "上一版没通过审稿,我不执行。把要求说具体点让我重新出方案。"
        tag = f"方案话题 {root}"
        try:
            bl = bl_factory()
            it = next((x for x in bl.items() if tag in (x.notes or "")), None)
            if it is None:
                title = f"[系统通知方案] {p.get('title') or ctx.get('title') or root}"[:150]
                it = bl.add(title, kind="feature", priority="P1", expert="gideon-dev", auto=True,
                            acceptance=["按方案执行;写操作走执行器 + request_id + 读回", "实测:在真运行位置确认结果,evidence 写实测段"],
                            notes=f"{tag}(Gideon 系统机器人,bl-7a57502d)。Alex 回「{text[:20]}」确认执行。审稿状态:{p['status']}。\n方案:{p['plan'][:1500]}")
        except Exception as e:  # noqa: BLE001 - creation failed: say so, do not record as scheduled, "do it" again to retry
            return f"建排期失败({type(e).__name__}: {str(e)[:120]}),还没执行,再回一次「做」重试。"
        p.update(status="scheduled", backlog_id=it.id, do_mid=mid)
    return f"收到「做」,已排期 {it.id} 自动派给 gideon-dev 执行(写操作仍走执行器确认 + 读回)。做完我回结果。"
