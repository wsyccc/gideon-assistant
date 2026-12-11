# -*- coding: utf-8 -*-
""""Find the root cause + file a backlog item" investigation tier for Elsa notification threads.

Motivation: the owner talks to Elsa inside notification threads, where she has the context, and expects her to locate
the problem like the dev main session would and file a backlog item for the dispatcher to fix. Previously, when asked
in an empty-email notification thread to "research the root cause and file a backlog item", Elsa replied that the cause
was unclear, while the root cause was readily visible in watch.log + imapfetch._fetch_raw.

Everything is decided / assembled by code; the model only does the "read the material, find the root cause" step:
- **Who and what triggers it** (`wants`): owner only (not the spouse), only in registered notification threads
  (notify_ctx has a record), and the message contains "root cause / research / file a backlog item ..." or
  "why / what happened" + a problem word; "no need to check / don't file" does not trigger.
- **Pre-selected sources** (`sources`): look up the notification's service in `config/services.toml` (log + code next
  to the entry script) + code named in `HINT_CODE`; Gmail notifications with the original mail pre-run `gmail.read_thread`.
- **Three tiers** (Qwen -> Codex -> Claude, the configured model order):
  (1) Qwen cannot read files -> code reads **secret-scanned** log excerpts / code (with line numbers) from the
  pre-selected sources into the prompt (redacted before leaving this host; the local model runs on another machine);
  (2) not acceptable (no verified evidence / unsure / asks for material) -> reuse the system bot's read-only
  investigation `sysagent.investigate` (Codex -> Claude, inspect tier, per-file secret deny, redacted prompt,
  code-verified evidence). All three fail -> `honest` reports what was checked.
- **Evidence**: every item is verified verbatim by `evcheck.Checker` (file + quote / capability-result quote); the
  reply's detail line lists `file:line「quote」`.
- **Filing** (`file_backlog`): needs a fix (action=fix) -> executor `backlog.add` (auto, with root cause / evidence /
  acceptance) + `queue.add` to the dispatcher; an existing item for the same issue (named by the model and verified to
  be among the candidates, or whose notes carry this thread's marker) -> `backlog.note`, never a new item;
  authorization / spending (`ops.risky_text`) -> filed but not queued. Request ids are pinned to the thread root
  (asking again in the same thread = executor replay, no duplicate); thread record in `elsa_inv.json`. Never changes
  code or writes to real systems (read-only investigation + backlog writes only).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from feishu_bot import sysagent as SA
from feishu_bot import sysbot
from feishu_bot.evcheck import Checker
from gideon.config import REPO_ROOT

OWNER = "alex"
FILE = "elsa_inv.json"
TAG = "Elsa 通知话题"   # marker persisted in backlog notes and matched by code; keep as-is
# Intent parsing of the family's Chinese messages (Chinese by design).
#: strong triggers: root cause / research / troubleshoot / file a backlog item / hand to dev
STRONG_RE = re.compile(r"根因|根本原因|研究(一)?下|查(一)?下(原因|根因|为啥|为什么|怎么回事)|查查(原因|为啥|为什么)|排查|"
                       r"(写|建|开|记|排|提)(一?个|一?条|到|进)?(排期|bug ?单)|排个期|派(给)?(活|dev)|交给派活", re.I)
#: "why" questions trigger only with a problem word ("why so expensive" asks about mail content -> normal conversation)
WEAK_RE = re.compile(r"为啥|为什么|怎么回事|咋回事|什么原因|啥原因|怎么又|咋又")
PROBLEM_RE = re.compile(r"空|错|不对|没(推|发|收到|提醒|反应|显示|更新)|重复|漏|乱|坏|失败|异常|bug|奇怪|莫名|怎么又|咋又|又(推|发|来)|不该",
                        re.I)
NEG_RE = re.compile(r"(不用|不要|别|先别|不必|不需要|无需|先不)(再)?(去)?(查|研究|写|建|排|派)")
_FILE_REQUEST = re.compile(r"(?:^|[，,。；;]|然后|并(?:且)?)\s*(?:请|帮我|请你)?\s*(?:再)?\s*"
                           r"(?:写|建|开|记|排|提)(?:一?[个条]|到|进)?\s*(?:排期|bug ?单)"
                           r"(?:吧|就行)?\s*[。！!]*\s*$", re.I)
_REPORTED_SPEECH = re.compile(r"转述|引用|复述|(?:说|提到|建议|告诉|叫|让|要求)(?:我|你|我们)?\s*(?:先|去|要|应该|得|查|写|建)")
_CONDITIONAL_FILE = re.compile(r"如果|假如|倘若|(?:等|我|Alex).{0,20}(?:点头|同意|确认|批准)", re.I)


def authorizes_backlog(text: str) -> bool:
    if (NEG_RE.search(text) or _REPORTED_SPEECH.search(text) or _CONDITIONAL_FILE.search(text)
            or any(c in text for c in "'\"“”‘’「」『』?？")):
        return False
    return bool(_FILE_REQUEST.search(text))
#: code named per notification service (repo-relative, pre-read for the local tier): root causes often live outside the entry script
HINT_CODE = {"gmail-watch": ("services/gmail_watch/imapfetch.py", "services/gmail_watch/watch.py")}
#: service-id words too generic to match related backlog items
GENERIC = frozenset({"watch", "daily", "service", "notify", "check", "sync", "cron", "info", "child", "course"})
ACTIVE = ("open", "doing", "blocked")
RECENT_DONE_DAYS = 14
MAX_ACTIVE = 10
MAX_DONE = 6
#: total / per-file cap (chars) of pre-read material in the local-tier prompt
PRE_BUDGET = 16000
PRE_FILE = 8000
LOG_AROUND = 6
LOG_TAIL = 40
EXTRA_KEYS = ("backlog_title", "acceptance", "existing")
QWEN_TIMEOUT = 300

# LLM prompts below produce Chinese answers for the family (Chinese by design).
PERSONA = ("你是 Elsa(Alex 家的管家)的根因调查员,正在 Lark 话题里替 Alex(非技术人员)查一条通知背后的问题。"
           "像他的开发主会话一样**自己动手查**:读这条通知来源服务的日志、读代码和 git 记录,找到真根因再回答。")

QWEN_PROMPT = """你是 Elsa(Alex 家的管家)的根因调查员。Alex 在一条通知的话题里让你查根因:像开发主会话一样,
根据下面系统已替你读好的日志 / 代码 / 数据找真根因(哪一步、哪段代码、为什么会这样)。
⛔ 不许只复述通知;⛔ 不许答「还没查清 / 看不到记录」;⛔ 不许向 Alex 要材料;你只读,不改任何东西。

【这条通知】
{ctx}

【话题里到现在为止】
{thread}

【Alex 说】{question}

【系统已替你读好的材料】(每行开头的「行号| 」是系统加的,不是原文;引用 quote 时不要带它)
{material}

【已有的相关排期】(同一件事就把单号写进 existing,系统会备注过去不新建)
{cands}

查完只输出一个 JSON 对象,不要别的字:
{{"conclusion": "一句话白话根因(≤60 字)",
  "what_happened": "白话说发生了什么、为什么(≤3 句)",
  "evidence": [{{"file": "<上面材料的完整路径>", "quote": "<文件里逐字复制的一句原文,至少 6 个字>", "saw": "<这句说明什么>"}}],
  "checked": ["查过的材料"],
  "sure": true,
  "best_guess": "sure=false 时必填:最可能的根因和理由",
  "verify": "sure=false 时必填:一步就能确认的方法",
  "action": "none 或 fix(要改代码 / 配置才能好 = fix;已经修过、不用改 = none)",
  "fix_note": "action=fix 时:根因在哪、要修什么(给开发看,可以有路径和函数名)",
  "backlog_title": "action=fix 时:排期标题(≤80 字,哪个服务什么病)",
  "acceptance": "action=fix 时:验收条件一句(测试 + 在它真运行的位置实测)",
  "existing": "上面已有排期里与这次根因是同一件事的单号,没有写空串",
  "todo_for_alex": "只有 Alex 本人能做的事;没有就写「不用你做」"}}
evidence 至少一条日志原句;根因在代码里就再给一条代码原句。系统会逐条核对 quote 是否逐字在文件里,核不上的不算。"""

EXTRA_RULE = """
【Elsa 调查档的额外要求】
- 先读【预选来源】里的日志和代码:根因要落到具体的日志行 / 代码行,evidence 至少一条日志原句,根因在代码里再给一条代码原句。
- JSON 里另加三个键:"backlog_title"(action=fix 时的排期标题,≤80 字,说清哪个服务什么病)、
  "acceptance"(action=fix 时的验收条件一句:测试 + 在它真运行的位置实测)、
  "existing"(下面【已有的相关排期】里与这次根因是同一件事的单号,没有写空串;已经修过的同一件事也写它,action 写 none)。
- 你只读:⛔ 不改代码、不写任何真系统;要修的写进 fix_note,系统会建排期交开发去修。"""


@dataclass
class Sources:
    service: str = ""
    logs: list[Path] = field(default_factory=list)
    code: list[Path] = field(default_factory=list)
    reads: list[tuple[str, dict]] = field(default_factory=list)

    def text(self) -> str:   # embedded in the Chinese prompt
        out = []
        if self.logs:
            out.append("日志:" + "、".join(str(p) for p in self.logs))
        if self.code:
            out.append("代码:" + "、".join(str(p) for p in self.code))
        if self.reads:
            out.append("可代跑的只读能力:" + "、".join(f"{c} {json.dumps(p, ensure_ascii=False)}" for c, p in self.reads))
        return "\n".join(out) or "(这个通知没登记来源服务;从仓库和状态目录里找)"


def wants(text: str, ctx: dict | None, actor_id: str) -> bool:
    """Whether this message opens the investigation tier: owner only, registered notification thread, asks for root cause / filing."""
    if actor_id != OWNER or not ctx:
        return False
    t = text or ""
    if NEG_RE.search(t):
        return False
    return bool(STRONG_RE.search(t) or (WEAK_RE.search(t) and PROBLEM_RE.search(t)))


def _expand(p: str, home: Path | None) -> Path:
    return Path(str(home or Path.home()) + p[1:]) if p.startswith("~") else Path(p)


def sources(ctx: dict, *, services=None, home: Path | None = None) -> Sources:
    """Pre-select sources: the service's registered log, entry script and sibling code (no tests), HINT_CODE, notification evidence files; pre-run Gmail original mail."""
    sid = str(ctx.get("service") or "")
    if services is None:
        try:
            from gideon.dev.deploy import load_services
            services = load_services()
        except (OSError, ValueError):     # registry unreadable / invalid (ConfigError is a ValueError): use only what the notification recorded
            services = []
    sv = next((s for s in services if getattr(s, "id", "") == sid), None)
    logs: list[Path] = []
    code: list[Path] = [REPO_ROOT / h for h in HINT_CODE.get(sid, ())]
    if sv is not None:
        if getattr(sv, "log", ""):
            logs.append(_expand(sv.log, home))
        for tok in [*str(getattr(sv, "command", "") or "").split(), str(getattr(sv, "script", "") or "")]:
            if tok.endswith(".py") and not tok.startswith("/"):
                entry = REPO_ROOT / tok
                code.append(entry)
                if entry.parent.is_dir() and entry.parent != REPO_ROOT:
                    code += sorted(p for p in entry.parent.glob("*.py") if not p.name.startswith(("test_", "conftest", "__init__")))
    for raw in ctx.get("evidence_paths") or ():
        p = _expand(str(raw), home)
        if p.is_file():
            logs.append(p)
    reads: list[tuple[str, dict]] = []
    mail = ctx.get("mail") if isinstance(ctx.get("mail"), dict) else {}
    if mail.get("message_id"):
        reads.append(("gmail.read_thread", {"message_id": str(mail["message_id"])}))
    return Sources(sid, _uniq_files(logs), _uniq_files(code), reads)


def _uniq_files(xs: list[Path]) -> list[Path]:
    return [x for i, x in enumerate(xs) if x.is_file() and x not in xs[:i]]


def _under(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def readable(p: Path, dirs, deny) -> bool:
    """Readable by the local tier = under this investigation's readable roots, not denied (incl. under denied dirs), name and content not secret-like (same rule as the cloud tier)."""
    try:
        rp = p.resolve()
    except (OSError, RuntimeError):
        return False
    if p.is_symlink() or not any(_under(rp, Path(d).resolve()) for d in dirs):
        return False
    if any(_under(p, Path(x)) or _under(rp, Path(x)) for x in deny):
        return False
    return not SA.SECRET_RE.search(p.name) and SA.content_secret(p) is False


def _numbered(lines: list[str], idx) -> str:
    return "\n".join(f"{i + 1}| {lines[i]}" for i in idx)


def needles(ctx: dict) -> list[str]:
    """Strings that identify this notification in logs: title, original mail subject (>= 4 chars without whitespace)."""
    mail = ctx.get("mail") if isinstance(ctx.get("mail"), dict) else {}
    out = [str(ctx.get("title") or "").strip(), str(mail.get("subject") or "").strip()]
    return [n for n in out if len(re.sub(r"\s", "", n)) >= 4]


def log_excerpt(path: Path, keys: list[str]) -> str:
    """Log excerpt: LOG_AROUND lines around lines matching the notification (last 3 hits); otherwise the last LOG_TAIL lines. Numbered."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    hits = [i for i, ln in enumerate(lines) if any(k in ln for k in keys)][-3:]
    if not hits:
        return _numbered(lines, range(max(0, len(lines) - LOG_TAIL), len(lines)))
    idx = sorted({j for h in hits for j in range(max(0, h - LOG_AROUND), min(len(lines), h + LOG_AROUND + 1))})
    return _numbered(lines, idx)


def code_text(path: Path, cap: int) -> str:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    out, n = [], 0
    for i, ln in enumerate(lines):
        row = f"{i + 1}| {ln}"
        if n + len(row) > cap:
            out.append(f"…(后面 {len(lines) - i} 行没放下)")
            break
        out.append(row)
        n += len(row) + 1
    return "\n".join(out)


def material(src: Sources, ctx: dict, dirs, deny) -> tuple[str, list[str]]:
    """Pre-read material for the local tier (secret-checked files only) -> (text, files read). Logs first, then named / entry code, total PRE_BUDGET."""
    parts, used, left = [], [], PRE_BUDGET
    keys = needles(ctx)
    for p, is_log in [*((p, True) for p in src.logs), *((p, False) for p in src.code)]:
        if left < 500 or not readable(p, dirs, deny):
            continue
        body = log_excerpt(p, keys) if is_log else code_text(p, min(PRE_FILE, left))
        if not body:
            continue
        body = body[:left]
        parts.append(f"===== {p} =====\n{body}")
        used.append(str(p))
        left -= len(body) + len(str(p)) + 12
    return "\n\n".join(parts) or "(没有能读的材料)", used


def _when(s: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def keywords(ctx: dict) -> list[str]:
    sid, cat = str(ctx.get("service") or ""), str(ctx.get("category") or "")
    out = [sid] if sid else []
    out += [w for w in re.split(r"[\s._\-]+", f"{sid} {cat}") if len(w) >= 4 and w.lower() not in GENERIC]
    return list(dict.fromkeys(w.lower() for w in out if w))


def candidates(bl, ctx: dict, root: str, now: datetime | None = None) -> list:
    """Related backlog items: notes carry this thread's marker, or title / notes mention the service (active, or done within
    RECENT_DONE_DAYS). Ranked by relevance (thread marker -> service in title -> notes only), with separate quotas for
    active (MAX_ACTIVE) and done (MAX_DONE) items, so many active items cannot crowd out a just-fixed one the model names."""
    now = now or datetime.now(timezone.utc)
    tag, keys = f"{TAG} {root}", keywords(ctx)
    sid = str(ctx.get("service") or "").lower()
    act, done = [], []
    for it in bl.items():
        title, hay = it.title.lower(), f"{it.title} {it.notes or ''}".lower()
        mine = tag in (it.notes or "")
        if not mine and not (keys and any(k in hay for k in keys)):
            continue
        rank = 0 if mine else 1 if sid and sid in title else 2 if any(k in title for k in keys) else 3
        when = str(getattr(it, "updated", ""))
        if it.status in ACTIVE or mine:
            act.append((rank, when, it))
        elif it.status == "done" and (_when(when) or now - timedelta(days=999)) >= now - timedelta(days=RECENT_DONE_DAYS):
            done.append((rank, when, it))
    return _pick(act, MAX_ACTIVE) + _pick(done, MAX_DONE)


def _pick(xs: list, n: int) -> list:
    """(rank, updated, item) -> rank ascending, newest first within a rank, take n."""
    return [it for _, _, it in sorted(sorted(xs, key=lambda x: x[1], reverse=True), key=lambda x: x[0])[:n]]


def cands_text(cands) -> str:
    return "\n".join(f"- {it.id}({it.status}):{sysbot.short(it.title, 160)}" for it in cands) or "(没有)"


def _rec(shared: Path) -> dict:
    try:
        return json.loads((shared / FILE).read_text())
    except (OSError, ValueError):
        return {}


def _rid(root: str, op: str, target: str = "") -> str:
    return "ei-" + hashlib.sha256(f"{root}|{op}|{target}".encode()).hexdigest()[:30]


def _run(ex, cap: str, params: dict, kind: str, sender: str, rid: str):
    out = ex.execute(cap, params, principal_kind=kind, principal_id=sender, request_id=rid)
    return out, ((out.receipt.result if out.receipt else None) or {})


def _notes(ans: SA.Answer, root: str, question: str, ctx: dict) -> str:
    ev = ";".join(ans.evidence[:6])
    return (f"{TAG} {root} (Elsa investigation). Notification: {ctx.get('title') or ctx.get('category')} (service {ctx.get('service') or '-'}). "
            f"Owner's words: {question[:200]}. Root cause: {ans.conclusion}. {ans.what_happened}\nFix: {ans.fix_note[:1200]}\n"
            f"Verified evidence (quotes code-checked against file / result): {ev[:1500]}")


#: executor semantics: failed = nothing done before side effects, receipt kept (same id replays) -> retry with a new id is safe;
#: unknown / other -> never change id (same as coordbot.RETRYABLE)
RETRYABLE = ("failed",)
# Reply phrases below are sent to the owner in Chinese (Chinese by design).
STATUS_CN = {"done": "已完成", "blocked": "卡住中", "doing": "在做", "dropped": "已撤销"}


def _queue(ex, iid: str, rid, settle, kind: str, sender: str) -> tuple[str, str]:
    """Hand to the dispatcher (queue.add) -> (status to record: ok / failed / unknown..., plain-language phrase)."""
    qo, _ = _run(ex, "queue.add", {"ids": iid}, kind, sender, rid("queue", iid))
    settle("queue", iid, qo)
    if qo.status == "succeeded":
        return "ok", ",已交派活器自动修"
    if qo.status in RETRYABLE:
        return qo.status, ",但交派活器这一步没成,再说一次「写排期」我补上"
    return qo.status, f",但交派活器这一步没确认({qo.status}),我不重复提交"


def file_backlog(ans: SA.Answer, *, root: str, question: str, ctx: dict, cands, ex, kind: str, sender: str,
                 shared: Path, lookup=None) -> tuple[str, str]:
    """-> (item id, plain-language sentence). No fix needed and no item for the same issue -> ("", "").
    Already filed / noted in this thread -> return that id (no duplicate); last queueing failed -> re-queue now; an item
    filed by this thread is done / dropped and needs fixing again = recurrence -> new generation.
    Request id = thread root + generation + step + failure count: failed retries with a new id, unknown keeps the old id
    (the executor only replays, never re-runs).
    lookup(id) -> full item: when the item to re-queue is not among candidates (quota / content changed), read it by id to
    judge risk; unreadable -> do not re-queue."""
    rec = dict(_rec(shared).get(root) or {})
    tries = {k: int(v) for k, v in (rec.get("tries") or {}).items()}
    gen = int(rec.get("gen", 0))
    by_id = {it.id: it for it in cands}

    def key(op: str, target: str = "") -> str:
        return f"{gen}:{op}:{target}"

    def rid(op: str, target: str = "") -> str:
        return _rid(root, op, f"{target}#{gen}#{tries.get(key(op, target), 0)}")

    def settle(op: str, target: str, out) -> None:
        if out.status in RETRYABLE:
            tries[key(op, target)] = tries.get(key(op, target), 0) + 1

    def save(**kw) -> None:
        with sysbot.txn(shared, FILE) as d:
            d[root] = {**{k: v for k, v in rec.items() if k not in ("tries", "gen")}, **kw, "tries": tries, "gen": gen}

    from gideon.coord import ops
    notes = _notes(ans, root, question, ctx)
    title = sysbot.short(str(ans.extra.get("backlog_title") or ans.conclusion), 140)
    acc = str(ans.extra.get("acceptance") or "") or "Identify and fix the root cause with a regression test; verify on the host where it actually runs that the issue is gone"

    def risk(it=None) -> str:
        """Risk words before queueing: this run's title + acceptance + full notes (scan all of it: long context can push risk
        words in fix_note past the first 600 chars), plus the linked old item's title / acceptance / notes -- checking only
        the old item would miss authorization / spending requirements added this time."""
        old_txt = [it.title, *getattr(it, "acceptance", ()), it.notes or ""] if it is not None else []
        return ops.risky_text(" ".join([title, acc, notes, *old_txt]))

    if rec.get("status") == "unknown" and not rec.get("id"):   # last add was unknown with no id: never resubmit same id with new params (executor rejects), never suggest retrying
        return "", "这个话题上次提交排期的结果不明(没读回单号),我不重复提交,在排期里看一眼有没有建上"
    if rec.get("id"):
        old = by_id.get(rec["id"])
        if not (ans.action == "fix" and old is not None and old.status in ("done", "dropped") and rec.get("op") == "add"):
            if rec.get("queue") in RETRYABLE:                    # filed last time but queueing failed: re-queue only if a fix is still needed
                head = f"这个话题之前已经{rec.get('said') or '记过排期'}"
                if ans.action != "fix":
                    return rec["id"], head + ",这次判不用修,没交派活器"
                if old is None:
                    try:
                        old = lookup(rec["id"]) if lookup else None
                    except Exception:                    # cannot read the old item -> cannot judge risk -> do not queue
                        old = None
                    if old is None:
                        return rec["id"], head + ",但这次读不到原排期全文、判不了风险,没交派活器,再说一次我补上"
                if r := risk(old):                      # do not record risky: stay failed and re-judge next time with that run's conclusion + old item
                    return rec["id"], head + f"(涉及「{r}」,要你先授权,没交派活器)"
                q, qs = _queue(ex, rec["id"], rid, settle, kind, sender)
                save(queue=q)
                return rec["id"], head + qs
            if rec.get("status") == "unknown":                  # last submit not read back: neither claim it was filed nor resubmit with a new id
                return rec["id"], f"这个话题上次提交到 {rec['id']} 的结果不明(没读回),我不重复提交"
            return rec["id"], f"这个话题之前已经{rec.get('said') or '记过排期'},不重复建"
        gen, rec = gen + 1, {"prev": rec["id"]}                 # item filed by this thread is done but needs fixing again = recurrence: new generation
    mine = next((it for it in cands if f"{TAG} {root}" in (it.notes or "") and it.id != rec.get("prev")), None)
    target = mine or by_id.get(str(ans.extra.get("existing") or "").strip()) or by_id.get(rec.get("prev") or "")
    queued, q = "", ""
    if target is not None and not (ans.action == "fix" and target.status in ("done", "dropped")):
        op = "note"
        out, res = _run(ex, "backlog.note", {"id": target.id, "text": notes[:1800]}, kind, sender, rid(op, target.id))
        settle(op, target.id, out)
        iid, said = target.id, f"备注到已有排期 {target.id}({STATUS_CN.get(target.status, '在排队')})"
        # thread filed an item (marker in notes) but the thread record was not saved (process died after add): re-queue,
        # never add again (new params under the same request id would be rejected by the executor)
        if out.status == "succeeded" and target is mine and ans.action == "fix" and target.status == "open":
            if r := risk(target):
                q, queued = "risky", f"(涉及「{r}」,要你先授权,没交派活器)"
            else:
                q, queued = _queue(ex, target.id, rid, settle, kind, sender)
    elif ans.action == "fix":
        op = "add"
        if target is not None:          # same issue's item is done but needs fixing again = recurrence: file new, point to it in notes
            notes += f"\nRelated done backlog item: {target.id} (fixed the same class of issue; recurred / incomplete fix)"
        risky = risk()
        out, res = _run(ex, "backlog.add", {"title": title, "kind": "bug", "priority": "P1", "expert": str(ctx.get("expert") or "gideon-dev"),
                                            "acceptance": acc, "notes": notes[:3000], "auto": not risky},
                        kind, sender, rid(op))
        settle(op, "", out)
        iid, said = str(res.get("id") or ""), ""
        if out.status == "succeeded" and iid:
            said = f"建了排期 {iid}"
            if risky:
                q, queued = "risky", f"(涉及「{risky}」,要你先授权,没交派活器)"
            else:
                q, queued = _queue(ex, iid, rid, settle, kind, sender)
    else:
        return "", ""
    if out.status == "unknown":
        said = f"提交了排期但读回没对上(结果不明),我不重复提交{(',单号可能是 ' + iid) if iid else ''}"
    elif out.status != "succeeded" or not iid:
        save()                                                  # record the failure count: next attempt uses a new request id
        return "", f"这次没记进排期({out.status}{':' + sysbot.short(out.message, 80) if out.message else ''}),再说一次「写排期」我重试"
    save(id=iid, status=out.status, said=said, op=op, queue=q)
    return iid, said + queued


_EV_RE = re.compile(r"^(.*?)「(.*)」:(.*)$", re.S)


def _short_path(p: str, home: Path | None = None) -> str:
    try:
        return str(Path(p).relative_to(REPO_ROOT))
    except ValueError:
        h = str(home or Path.home())
        return "~" + p[len(h):] if p.startswith(h + "/") else p


def line_of(path: Path, quote: str) -> int:
    """Line number of the quote in the file (first 40 non-whitespace chars of its first line); not found = 0."""
    key = re.sub(r"\s+", "", (quote or "").strip().splitlines()[0] if (quote or "").strip() else "")[:40]
    if len(key) < 4:
        return 0
    try:
        with open(path, errors="replace") as fh:
            for i, ln in enumerate(fh, 1):
                if key in re.sub(r"\s+", "", ln):
                    return i
    except OSError:
        return 0
    return 0


def refs(ev: list[str], home: Path | None = None) -> list[str]:
    """Verified evidence -> `file:line「quote」` (capability results -> `capability「quote」`)."""
    out = []
    for e in ev:
        m = _EV_RE.match(e)
        if not m:
            continue
        src, quote = m.group(1).strip(), m.group(2).strip()
        p = Path(src)
        if p.is_absolute():
            n = line_of(p, quote)
            out.append(f"{_short_path(src, home)}{':' + str(n) if n else ''}「{sysbot.short(quote, 70)}」")
        else:
            out.append(f"{src}「{sysbot.short(quote, 70)}」")
    return out


def render(ans: SA.Answer, said: str, ev_refs: list[str]) -> str:
    """Owner reply: three sections + detail line (evidence file:line): conclusion -> what happened (+ best guess) -> what you need to do (filing result)."""
    what = ans.what_happened + (f" 最可能:{ans.best_guess}" if ans.best_guess else "")
    if said:
        todo = f"不用你做。{said}。"
    elif ans.action == "fix":
        todo = "不用你做。"
    else:
        todo = "不用你做,这个不用改代码,没建排期。"
    if ans.verify:
        todo += f"想确认的话:{ans.verify}"
    if ans.todo and ans.todo != SA.NO_TODO and not SA.MANUAL_RE.search(ans.todo):
        todo += f"另外要你:{ans.todo}"
    detail = "细节:证据 " + ";".join(ev_refs[:4]) if ev_refs else ""
    if ans.action == "fix" and ans.fix_note:
        detail = (detail + ";" if detail else "细节:") + "要修:" + sysbot.short(ans.fix_note.split("\n已核证据")[0], 160)
    return "\n".join(x for x in (f"结论:{ans.conclusion}", f"发生了什么:{what}", f"要你做什么:{todo}", detail) if x)


def honest(used: list[str], cands) -> str:
    """No tier produced an acceptable answer: report what was read; never invent a cause, never say "not figured out yet", never ask the owner for material, never file."""
    names = "、".join(_short_path(u) for u in used[:4]) or "这条通知的来源日志和代码"
    rel = f";相关排期有 {', '.join(it.id for it in cands[:3])}" if cands else ""
    return (f"结论:这次轮流用了三个模型去查,都没拿到能逐字核对的证据,我不编根因,也先不建排期。\n"
            f"发生了什么:读了 {len(used) or '几'} 份材料,没找到能对上这条通知的记录{rel}。\n"
            f"要你做什么:不用你做;过几分钟再说一次「研究一下根因」,我换个思路重查。\n"
            f"细节:读过 {names}")


def has_log_evidence(ev: list[str], logs) -> bool:
    """At least one verified item comes from a pre-selected source log (compared after resolving; symlinks / ~ accepted). No pre-selected log = not required."""
    if not logs:
        return True
    want = set()
    for p in logs:
        want.add(str(p))
        try:
            want.add(str(Path(p).resolve()))
        except (OSError, RuntimeError):
            pass
    for e in ev:
        m = _EV_RE.match(e)
        if not m:
            continue
        src = m.group(1).strip()
        try:
            alts = {src, str(Path(src).resolve())}
        except (OSError, RuntimeError, ValueError):
            alts = {src}
        if alts & want:
            return True
    return False


# Feedback strings below go into the Chinese model prompt (Chinese by design).
NO_LOG = "没有一条来源日志里的原句证据(先读【预选来源】的日志,找到这条通知对应的那几行)"


def qwen_tier(prompt: str, chk: Checker, run, reads, read_fn, logs=()) -> tuple[SA.Answer | None, str]:
    """Tier 1, Qwen (pre-read material only, cannot read files). -> (acceptable answer, rejection reason). Unsure also counts as rejected -> escalate to Codex -> Claude."""
    from gideon.agents.high import scrub_for_cloud
    from gideon.agents.runner import AgentTask
    task = AgentTask(name="elsa-investigate", prompt=scrub_for_cloud(prompt), expect="json", required_keys=("conclusion", "evidence"),
                     tools="none", timeout_sec=QWEN_TIMEOUT)
    if reads and read_fn is not None:
        task = SA._with_reads(task, task.prompt, reads, read_fn, chk.reads)
    res = run(task, chain=("qwen",))
    if not res.ok:
        return None, "本地模型没回上"
    data = res.data or {}
    why, ev = SA._gate(data, None, chk)
    if not why and not has_log_evidence(ev, logs):
        why = [NO_LOG]
    if not why and (data.get("sure") is False or SA.sys_unsure(SA._s(data.get("conclusion"))) or SA.sys_unsure(SA._s(data.get("what_happened")))):
        why = ["拿不准根因"]
    if why:
        return None, ";".join(why) + f"。它的回答:{json.dumps(data, ensure_ascii=False)[:1200]}"
    return SA._answer(data, "qwen", ev, EXTRA_KEYS), ""


def handle(ctx: dict, question: str, *, root: str, thread_text: str, reg, read_fn, ex, kind: str, sender: str, bl, shared: Path,
           run=None, investigate=None, root_dirs: tuple[str, ...] | None = None, services=None, now: datetime | None = None,
           home: Path | None = None, ack=None, cancelled=None, allow_backlog=True) -> str | None:
    """Investigate + file, -> reply to the owner (three sections + detail). All tiers fail -> `honest` (no filing).
    Cloud-tier answer without source-log evidence -> reply, but never file / note. cancelled() true (a new message
    arrived in the thread mid-investigation) -> None, no backlog writes at all."""
    from gideon.agents.runner import run_agent
    run = run or run_agent
    if ack:                              # cloud tiers may take minutes: acknowledge first
        ack()
    src = sources(ctx, services=services, home=home)
    base_dirs = root_dirs if root_dirs is not None else SA.roots(ctx, home=home)
    dirs, deny = SA.secret_files(base_dirs)
    cands = candidates(bl, ctx, root, now)
    mat, used = material(src, ctx, dirs, deny)
    chk = SA.checker(ctx, dirs, deny)
    prompt = QWEN_PROMPT.format(ctx=sysbot.ctx_block(ctx)[:6000], thread=thread_text[:6000], question=question[:600],
                                material=mat, cands=cands_text(cands))
    logs = [p for p in src.logs if readable(p, dirs, deny)]     # only require readable source logs (unreadable / secret-blocked ones are not required)
    ans, why = qwen_tier(prompt, chk, run, src.reads, read_fn, logs)
    if ans is None:
        ctx_text = (sysbot.ctx_block(ctx) + f"\n\n【预选来源】\n{src.text()}\n\n【已有的相关排期】\n{cands_text(cands)}" + EXTRA_RULE)
        tried = f"\n【前一档(本地模型,只看了系统预读的 {len(used)} 份材料)不合格】{why[:1800]}\n"
        ans = (investigate or SA.investigate)(ctx, ctx_text, thread_text, question, reg=reg, read_fn=read_fn, root_dirs=base_dirs,
                                              tried=tried, persona=PERSONA, extra_keys=EXTRA_KEYS)
    if cancelled and cancelled():
        return None
    if ans is None:
        return honest(used, cands)
    if not allow_backlog:
        return render(SA.Answer(**{**ans.__dict__, "action": "none"}), "只读调查完成，没有登记排期。",
                      refs(ans.evidence, home))
    if not has_log_evidence(ans.evidence, logs):
        said = "证据里没有这条通知来源日志的原句,先不建排期,再说一次「研究一下根因」我重查"
        return render(SA.Answer(**{**ans.__dict__, "action": "none"}), said, refs(ans.evidence, home))
    _, said = file_backlog(ans, root=root, question=question, ctx=ctx, cands=cands, ex=ex, kind=kind, sender=sender, shared=shared,
                           lookup=lambda i: next((it for it in bl.items() if it.id == i), None))
    return render(ans, said, refs(ans.evidence, home))
