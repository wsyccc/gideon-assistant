# -*- coding: utf-8 -*-
"""Replies to the "Gideon System" bot: the owner replies in a system-notification thread → diagnose with that notification's context;
decisions get a "✅ 确认 / ❌ 取消" (confirm / cancel) button card (`askcard`; typed "修 / 做" still works) → **code** creates a backlog item (with the notification
evidence) auto-dispatched to gideon-dev; when the item is done / blocked, the result and evidence are posted back in the original thread.

- Notification context = `notify_ctx.json` (stored by notifyfeishu per message id: source expert / category / service / evidence); looked up by thread root id.
- Only the owner is accepted (principal kind=`feishu_system`, id = union_id, registered in config/actors.toml); unregistered senders never reach a model (checked in bot.py).
- Backlog items are created only by buttons / confirmation words, never by a model; one item per notification per thread (fixes.json maps root → backlog id; redelivery / repeated confirmation does not create another).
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
from gideon import askwords
from gideon.coord import filing
from gideon.dev import backlogdedup as DD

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
#: a reviewed plan ending with this sentence = attach a button card below (the bot recognizes it; ⛔ never ask them to type)
PLAN_CONFIRM = "点卡上的「确认」我才动手(写操作仍会先让你确认)。"
#: conclusion line when the fix flow could not schedule (the button card uses it to decide "may click again")
NOT_SCHEDULED = "结论:这条还没排上"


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


def queued_note(bl, item_id: str, uid: str = "") -> str:
    """Read back the source of truth after creating an item: in the DB → ""; only in the local outbox / read-back failed → one honest sentence (⛔ never claim it will be auto-dispatched).
    uid = the write that appended a note on a dedup reuse (the item is already in the DB, what to verify is that the note got in)."""
    read = getattr(bl, "read_back", None)
    try:
        if uid and not bl.op_landed(uid):
            return f"已有单子 {item_id},这次补的备注只记在本机、还没进库(库没连上),补交后才看得到。"
        if read is None or read(item_id) is not None:
            return ""
    except Exception:      # cannot read back: unknown whether it got in, say so
        return f"单子 {item_id} 已提交,但读回失败,进没进库没核到;我核对后告诉你。"
    return f"单子 {item_id} 只记在本机、还没进库(库没连上),补交进库后才会派。"


def unlanded_note(bl, it, tag: str) -> str:
    """An old item recognized on replay: if this time's content is only in the local outbox (not in the DB row), say so."""
    if not filing.unlanded(bl, it, tag):
        return ""
    return f"单子 {it.id} 里这次的内容还没进排期库(库没连上),补交进库后才算排上。"


def schedule(root: str, ctx: dict, alex_text: str, bl, extra: str = "") -> object:
    """Create a backlog item for a notification (bug / auto). Deduplicated first by the "通知话题 <root>" tag in notes."""
    tag = f"通知话题 {root}"
    if old := filing.already(bl.items(), tag):
        return old
    title = f"[系统通知] {ctx.get('title') or ctx.get('category')}"[:150]
    acc = [f"查明并修复通知所指问题(来源专家 {ctx.get('expert')},分类 {ctx.get('category')},服务 {ctx.get('service') or '-'})",
           "实测:在它真运行的位置确认问题消失;完成后系统会把你的 evidence 摘要回到原 Lark 话题"]
    notes = (f"{tag}(Gideon 系统机器人,bl-fc1d721f)。Alex 确认修(原话:{alex_text[:40]})。"
             f"证据:{(ctx.get('evidence') or '-')[:800]}" + (f"\n{extra[:800]}" if extra else ""))
    return filing.file(bl, title, kind="bug", priority="P1", expert="gideon-dev", acceptance=acc, notes=notes, auto=True,
                       topic=root, source=tag, newer_wins=True)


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
    """The fix flow: used when the owner replies "fix" or the system-thread investigation agent decides a fix is needed (sysagent action=fix);
    runs the graph `sys-fix` (`fixflow`). finding = root cause / what to fix found by the investigation (passed to the fixer and the backlog note); diag = the investigation's (conclusion, what happened),
    merged into the single final reply (⛔ never a diagnosis message followed by a result message); one fix / backlog item per thread.
    Facts in the reply (backlog id, who picks it up) come only from code. cancelled() true (a new message arrived after the ack) → empty string,
    ⛔ no fixer, no backlog item (the new message joins a new batch); once the fixer has run, a backlog item is still created for the record (unclear results are never re-run)."""
    from feishu_bot import fixflow       # nodes import this module back, ⛔ no module-level import (circular)
    return fixflow.run(fixflow.Repair(shared, root, mid, text, bl_factory, fixer=fixer, thread_fn=thread_fn, ack=ack,
                                      finding=finding, diag=diag, cancelled=cancelled))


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
        fs.reply_text(mid0, msg, key=f"fix-{it.id}-" + hashlib.sha256(f"{mid0}\n{msg}".encode()).hexdigest()[:8])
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


# "remember it / add to the whitelist / stop reporting it" (seen in a security alert thread): this asks for an **execution plan** that changes the baseline / whitelist,
# going propose → review → owner replies "做" → create the backlog item; ⛔ no canned "unsupported action" reply, ⛔ no "I can't remember".
# Imperatives only: "is this port in the whitelist", "why does it still report after whitelisting", "don't whitelist yet, find the cause", "did you remember" do not count
_STOP = r"(报(?![错表价名告])|提醒|告警|通知|推送)"      # "别再报错" wants the root cause fixed, not a whitelist entry
WHITELIST_RE = re.compile(r"(写|加|放|登记|记)(到|进|入)?(白名单|基线)|收(进|入)(白名单|基线)|加白(名单|吧|了|$|[,，。 ])|"
                          rf"记住.{{0,12}}(别|不要|不再|就不|不用)再?{_STOP}|"
                          rf"(以后|下次|今后)就?(别|不要|不用|甭)再?{_STOP}|(别|不要|甭)再{_STOP}|"   # a bare "不再报" / "不用再提醒" is mostly a statement
                          r"忽略掉?(它|这个|这条|这类|这种)")
WHITELIST_NO_RE = re.compile(r"(不|别|先别|甭|不想|不能)(要|用)?(加|写|放|登记|记|收)(到|进|入)?(白名单|基线|白)|"
                             r"(不|别|先别|甭)(要|用)?忽略|已经(加|写|放|登记|记|收|在)|(应该|估计|可能)就?不再|"
                             r"(?<!不用)(?<![别不])修(一下|下|好|掉|复|吧|$)|"      # fixing the root cause ≠ whitelisting to hide the alert; also negations / statements ("already whitelisted", "once fixed it should stop reporting")
                             r"还在?(报|提醒|告警|通知)|为什么|为啥|怎么还|怎么让|是不是|有没有|[吗么呢][?？]?$|[?？]$")


def is_whitelist_request(text: str) -> bool:
    t = (text or "").strip()
    return bool(WHITELIST_RE.search(t)) and not WHITELIST_NO_RE.search(t)


def whitelist_hint(ctx: dict | None) -> str:
    """The system approach shown to the planning / reviewing model when asked to "stop reporting" (picked by code from the notification category); only a hint, execution still needs review + the owner's confirmation."""
    if str((ctx or {}).get("category") or "").startswith("netsec"):
        return ("【加白名单的系统做法】网安巡检的「新对外监听端口」要以后不再报 = 在仓内 services/home_network_monitor/config.json 的 "
                "expected_listeners 登记这条监听(协议 + 绑定地址 + 端口 + note 写清是谁的服务),对外服务端口同时进 "
                "local_inbound_service_ports;巡检读的是运行副本 ~/services/home-network-monitor/config.json,要先备份再同步。"
                "同端口换绑 0.0.0.0 / 别的地址照报。先只读查清是哪个进程 / 服务,再出这份方案;Alex 在按钮卡上确认才建排期执行。"
                "⛔ 说「记不住 / 做不到 / 不支持」。")
    return ("【以后不再报的系统做法】Alex 要这类通知以后别再报:查清是哪条规则 / 阈值 / 登记表触发的,出方案说清改哪个配置让它不再报、"
            "改了会少报什么;Alex 在按钮卡上确认才建排期执行。⛔ 说「记不住 / 做不到 / 不支持」。")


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
        if PLAN_CONFIRM in body:      # the model's "reply X" line was already replaced by this sentence, do not attach it again
            return body
        if plain.problem(body) is None:
            return f"{body}\n{tail}"
        return f"结论:处理方案已核对。\n发生了什么:{body}\n要你做什么:{tail}"
    out = plainify(body, rewrite=default_plain_rewrite())     # rewrite with escalating models (Qwen → Codex → Claude)
    if out == plain.FALLBACK:      # all failed → code template built from the original answer; ⛔ never send a "withheld" placeholder
        out = plain.template("", body)
    if tail and tail != PLAN_CONFIRM:      # unreviewed: also delete a "reply 做 and I will…" the rewriter wrote again, ⛔ it would become an item-creating card that bypasses review
        out = _no_asks(out)
    return f"{out}\n{tail}" if tail and tail not in out else out


def _no_asks(text: str) -> str:
    """Body without buttons: drop whole promises that ask them to type (⛔ left in, they become an item-creating card that bypasses review)."""
    return askwords.strip_asks(text, replace="现在不用回话。")[0] or "这次没拿到可用的方案。"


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
                     prompt=f"{ctx_block(ctx)}\n\n{(whitelist_hint(ctx) + chr(10) + chr(10)) if wants_plan and is_whitelist_request(question) else ''}"
                            f"{('【已只读查到的证据(以此为准,别再说读不到)】' + chr(10) + evidence + chr(10) + chr(10)) if evidence else ''}Alex 在系统通知话题里说:{question}\n请给出诊断结论与处理方案(只读查证;写操作 / 代码改动不要自己做)。")
    unchecked = "这版我没核对过,先不能直接做。"
    try:
        res = refine(task, draft)
    except Exception:  # noqa: BLE001 - review flow itself failed: still give the plan, say plainly it was not checked
        with txn(shared, PLANS_FILE) as d:      # they asked for a new version: the previous approval is void, ⛔ one "好" must not dispatch the old one
            if not cancelled() and (d.get(root) or {}).get("status") != "scheduled":
                d[root] = {"status": "unapproved", "plan": "", "src_mid": mid}
        return _no_asks(draft), unchecked
    # the model writes "reply 修 and I create the item" in plans: reviewed ones switch to button clicks (card below); unreviewed have no button, drop the sentence
    from gideon.agents.high import CLIP

    from feishu_bot.modelturn import mask_secrets
    raw = mask_secrets(res.plan or draft)      # the plan goes into plans.json / checkpoint / backlog notes: mask credentials first (shown and executed are one copy)
    verdict = "too_long" if res.verdict == "approved" and len(raw) > CLIP else res.verdict      # longer than what was reviewed = the tail was not reviewed
    plan = askwords.strip_asks(raw, buttons=True)[0] if verdict == "approved" else _no_asks(raw)
    draft = _no_asks(draft)
    with txn(shared, PLANS_FILE) as d:
        if cancelled():
            return draft, unchecked
        if verdict == "approved":
            d[root] = {"status": verdict, "plan": plan, "src_mid": mid, "title": (ctx or {}).get("title", question[:40])}
            if wants_plan:
                d[root]["status"] = "awaiting_delivery"
        else:
            d[root] = {"status": "unapproved", "plan": "", "src_mid": mid}
    if verdict == "approved":
        return plan, PLAN_CONFIRM
    if verdict == "too_long":
        return plan, "这版太长、我没核对完,先不能直接做;让我缩短重出一版。"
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


def load_plans(shared: Path) -> dict:
    try:
        return json.loads((shared / PLANS_FILE).read_text())
    except (OSError, ValueError):
        return {}


PLAN_ADDS_FILE = "plan_adds.json"      # recorded before the item is written: recognizable even if the process dies midway
PLAN_UNSURE = "上次建单跑到一半就出错了,建没建成不确定;我核对后告诉你,⛔ 先别重复确认。"


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _mark_add(shared: Path, tag: str, on: bool) -> None:
    with txn(shared, PLAN_ADDS_FILE) as d:
        if on:
            d[tag] = True
        else:
            d.pop(tag, None)


def do_plan(shared: Path, root: str, mid: str, text: str, bl_factory, *, delivered: bool = False, same=None) -> tuple[bool, str]:
    """Create a backlog item for gideon-dev from a reviewed plan (shared by button card and typing) → (created / already exists, one sentence).
    delivered = from the button on the plan card: being able to click means it arrived (⛔ reject it for "delivery not recorded yet")."""
    ctx = load_ctx(shared, root) or {}
    with txn(shared, PLANS_FILE) as d:
        p = d.get(root)
        if not p:
            return False, "这个话题里还没有审过的方案,没有可做的。先问我怎么处理。"
        if p["status"] == "scheduled":
            return True, f"这个方案已经排期 {p['backlog_id']} 了。"
        if p["status"] == "awaiting_delivery" and not delivered:
            return False, "上一版没有确认完整送达，暂时不能执行。请让我重新发方案。"
        if p["status"] not in ("approved", "awaiting_delivery"):
            return False, "上一版没通过审稿,我不执行。把要求说具体点让我重新出方案。"
        if same is not None and not same(p.get("plan")):
            return False, "方案在发卡后改过,这张作废;请看最新的方案。"
        tag = f"方案话题 {root}#{hashlib.sha256(str(p.get('plan')).encode()).hexdigest()[:8]}"    # versioned: a new plan is a new item
        try:
            bl = bl_factory()
            old, head = f"方案话题 {root}(", str(p.get("plan"))[:300]      # items created before versioning: same thread and same text also count
            it = next((x for x in bl.items() if filing.tagged(x, tag) or old in (x.notes or "") and head in x.notes), None)
            if it is None:
                if load_json(shared / PLAN_ADDS_FILE).get(tag):      # the process died midway last time and the item is not found: ⛔ another one
                    return False, PLAN_UNSURE
                title = f"[系统通知方案] {p.get('title') or ctx.get('title') or root}"[:150]
                _mark_add(shared, tag, True)
                # an item being worked on cannot take a new plan (that session does not see appended notes): open another, after the same thread's one
                busy = [x for x in bl.items() if x.status == "doing"]
                it = filing.file(bl, title, kind="feature", priority="P1", expert="gideon-dev", auto=True, topic=root, source=tag,
                                 exclude=[x.id for x in busy], newer_wins=True, depends_on=[x.id for x in busy if root in DD.history(x)],
                                 acceptance=["按方案执行;写操作走执行器 + request_id + 读回", "实测:在真运行位置确认结果,evidence 写实测段"],
                                 notes=f"{tag}(Gideon 系统机器人,bl-7a57502d)。Alex 确认执行({text[:20]})。审稿状态:{p['status']}。\n方案:{p['plan']}")   # full text: the limits / rollback / acceptance they approved ⛔ must not be cut
        except Exception as e:  # noqa: BLE001 - creation failed: say so, do not record as scheduled, confirm again to retry
            from gideon.dev.backlog import BacklogError
            if isinstance(e, BacklogError):      # explicitly rejected by the backlog layer = nothing written
                _mark_add(shared, tag, False)
            elif load_json(shared / PLAN_ADDS_FILE).get(tag):      # failed midway through the write
                return False, PLAN_UNSURE
            return False, f"建排期失败({type(e).__name__}: {str(e)[:120]}),还没执行,过一会儿再确认一次。"
        p.update(status="scheduled", backlog_id=it.id, do_mid=mid)
        note = queued_note(bl, it.id, filing.reuse_uid(it)) or unlanded_note(bl, it, tag)
    if dup := filing.reused_text(it):
        return True, note or f"{dup}做完我回结果。"
    return True, note or f"已排期 {it.id} 自动派给 gideon-dev 执行(写操作仍走执行器确认 + 读回)。做完我回结果。"


def drop_open_plan(shared: Path, root: str) -> None:
    """Something new to decide appeared in the thread (a new diagnosis needs a fix): the old unscheduled plan is void."""
    with txn(shared, PLANS_FILE) as plans:
        if (plans.get(root) or {}).get("status") in ("approved", "awaiting_delivery"):
            plans.pop(root)


def takes_do(shared: Path, root: str, text: str) -> bool:
    """Will this sentence make handle_do act. The bot's reply target / delivery-time check and execution use the same criterion, ⛔ execution accepting what the check missed."""
    return is_do(text) or askwords.is_yes(text) and bool(load_plans(shared).get(root))


def handle_do(shared: Path, root: str, mid: str, actor_id: str, text: str, bl_factory) -> str | None:
    """Owner typed a confirmation (compat for when no button card was attached): schedule only a reviewed plan; never act without one. → reply; not a confirmation word / wrong identity → None."""
    if actor_id != APPROVER or not takes_do(shared, root, text):
        return None
    return do_plan(shared, root, mid, text, bl_factory)[1]
