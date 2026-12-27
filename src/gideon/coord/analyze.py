# -*- coding: utf-8 -*-
"""Coordinator root-cause analysis: "why xxx" -> strong model (Codex -> Claude, auto account switching) combines the full
thread / notification evidence / backlog summary / dispatch status / service logs (read-only) into "root cause + proposed
fix + which items to file". It only produces a plan. ⛔ It never files or enqueues; that happens in code (coordbot) only
after the owner confirms.

The model only does semantic analysis; the proposal shape (title / acceptance / priority / queue position) is validated in
code by `parse_plan` and invalid ones are dropped. ⛔ Model output never becomes a backlog item directly.

The prompt, evidence section titles and the rendered plan are Chinese by design: the output is read by the owner on Feishu."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import askwords
from ..config import REPO_ROOT
from ..dev import backlog as B
from ..dev import dispatch as D
from ..dev import dispatchhost as DH
from ..dev import mainsession as MS

MAX_PROPOSALS = 5
MAX_ITEMS = 3                       # max number of item details included in field evidence
ITEM_CAP, HIST_CAP, TICK_CAP, LOG_CAP = 2500, 2400, 2500, 5000   # per-section char caps (capped separately so a long early section cannot crowd out the newest logs)
TAIL_BYTES = 64 * 1024              # max bytes read from a log tail (large logs are never read whole)
GB_RE = re.compile(r"\bbl-[0-9a-f]{8}\b", re.ASCII)      # ASCII mode: matches ids glued to Chinese text, e.g. "为啥bl-xxxxxxxx卡住" (why is bl-... stuck)
# Cookie / Authorization headers: mask only the credential per value grammar (keep the error later on the same line);
# folded continuation lines are recognized by grammar (not by the previous line's trailing punctuation)
_TOK = r"[\w.!#$%&'*+^`|~/-]+"                                    # RFC 7230 token (+ /), excluding ( ) " whitespace ; , =
_CVAL = r'(?:"(?:[^"\\\n]|\\.)*"|(?:[^\s;,"][^\s;,]*)?)'                       # quoted (with \" escapes and spaces) or unquoted
_PAIR = _TOK + r"[ \t]*=[ \t]*" + _CVAL                            # k=v, also k = v (common in Digest params)
COOKIE_VAL = rf"(?:{_PAIR}|{_TOK})(?:[ \t]*[;,][ \t]*(?:{_PAIR}|{_TOK})?|[ \t]+{_PAIR})*[;,]?"   # a=1; b=2 / single value / Set-Cookie attributes
AUTH_VAL = rf"\S+(?:[ \t]+(?:{_PAIR}(?:[ \t]*,[ \t]*{_PAIR})*,?|\S+))?"                          # scheme + credential (one word) / k=v, k=v
HDR_RE = re.compile(rf"(?i)\b(?:(?P<sk>set-cookie[ \t]*:[ \t]*)(?P<sv>[^\n]*)|(?P<ck>cookie[ \t]*:[ \t]*)(?P<cv>{COOKIE_VAL})?"
                    rf"|(?P<ah>(?:proxy-)?authorization[ \t]*[:=][ \t]*)(?P<av>{AUTH_VAL})?)"
                    rf"(?P<bad>(?=\S)[^\n]*|(?=[^\n]*[;,][ \t]*{_TOK}[ \t]*=)[^\n]*)?")
# Set-Cookie: response header with dates/spaces in attributes and merged values (`...GMT, remember_me=...`), rarely
# followed by an error on the same line -> mask the whole rest of the line.
# bad: value followed by non-whitespace = unparseable ({"token":...} / "x" / abc@def / unclosed quote), or a later
# `; k=` / `, k=` chain on the same line -> mask the rest of the line
_QV = r'"(?:[^"\\\n]|\\.)*"'
CONT_RE = re.compile(rf"[ \t]+(?P<v>{_QV}(?:[ \t]*[;,][ \t]*{COOKIE_VAL})?[;,]?|{COOKIE_VAL})")   # folded continuation: leading whitespace + a cookie-value-like prefix (may start quoted)
CHAIN_RE = re.compile(rf"[;,][ \t]*{_TOK}[ \t]*=")
_OPEN = (";", ",")                  # header value ending with these = unfinished; the next indented line is a full continuation
# (⛔ do not add "=": base64 padding as in Bearer YWJjZA== would look unfinished)
LINE_CAP = 400                      # per-line cap after redaction: keep head 120 + tail 280 (the latest error is often at the end)
TEXT_SECRET_RE = re.compile(r"(?i)\b((?:cookie|set-cookie|pwd|passwd|session(?:id)?|sid|credential)s?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)")
AUTH_SCHEME_RE = re.compile(r"(?i)\b(basic|bearer|digest)\s+[A-Za-z0-9+/=._~-]{3,}")   # standalone auth credentials (short ones masked too)
JWT_RE = re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}")
JSON_SECRET_RE = re.compile(r'(?i)("[^"]*(?:pass(?:word|wd)?|token|secret|api[-_]?key|auth|cookie|key)[^"]*"\s*:\s*)("(?:[^"\\]|\\.)*"|[^\s,}]+)')
#: whole PEM private key block; logs are tail-read, so only the END marker (mask everything before it) or only the BEGIN may remain
PEM_RE = re.compile(r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
                    r"|\A.*?-----END [A-Z ]*PRIVATE KEY-----")
QUEUE_RE = re.compile(r"^(end|front|after:bl-[0-9a-f]{8})$")
# Chinese by design: evidence section titles inside the Chinese coordinator prompt.
LOG_TITLES = ("派活历史(末 8 条)", "派活器日志 tick.log(末 25 行)", "派活会话日志 dispatch.log(末 40 行)")

PROMPT = """你是 Gideon 系统机器人的「协调员」,替 Alex(非技术人员)分析系统问题。只读调查,⛔ 不要改任何文件、不要建单、不要重启服务。
下面的【现场证据】是代码替你预读好的(派活状态目录的日志尾部、点名排期的详情与派活记录);状态目录在仓外,你的只读工具读不到,⛔ 别去查,以这里为准。
你的只读工具只用来读仓内代码与文档。
{ctx}

【现场证据(代码预读)】
{evidence}

【Alex 现在说的】{question}
{revise}
【排期库摘要(在办)】
{digest}

【派活状态】{dispatch}

请先查清根因(要有证据:哪个文件 / 日志 / 排期号),再给出怎么修。只输出一个 JSON 对象,不要别的字:
{{"conclusion": "一句话结论(白话,是不是问题、原因是什么)",
  "what_happened": "发生了什么(白话,≤3 句,可带一个数字对比)",
  "todo_for_alex": "要 Alex 做什么(没有就写 不用你做)",
  "evidence": "证据(文件 / 日志 / 排期号,一行)",
  "proposals": [{{"title": "排期标题(白话)", "acceptance": ["验收条件,含一条 实测:…"], "priority": "P0|P1|P2", "kind": "bug|feature|chore", "queue": "end|front|after:bl-xxxxxxxx"}}]}}
proposals 最多 {maxp} 条;如果现有排期已经覆盖这个问题,proposals 留空并在 conclusion 里说是哪一单。"""


@dataclass
class Proposal:
    title: str
    acceptance: list[str]
    priority: str = "P1"
    kind: str = "bug"
    queue: str = "end"


@dataclass
class Plan:
    conclusion: str
    what_happened: str = ""
    todo: str = "不用你做"
    evidence: str = ""
    proposals: list[Proposal] = field(default_factory=list)


def parse_plan(data: dict) -> Plan | None:
    """Validate the model JSON in code -> Plan; missing conclusion = None (treated as no analysis). Invalid proposals are
    dropped individually, the rest kept."""
    if not isinstance(data, dict) or not str(data.get("conclusion") or "").strip():
        return None
    props = []
    for p in (data.get("proposals") if isinstance(data.get("proposals"), list) else [])[:MAX_PROPOSALS]:
        if not isinstance(p, dict) or not str(p.get("title") or "").strip():
            continue
        acc = [str(a).strip() for a in (p.get("acceptance") if isinstance(p.get("acceptance"), list) else []) if str(a).strip()]
        if not acc:
            continue
        pr = p.get("priority") if p.get("priority") in B.PRIORITIES else "P1"
        kd = p.get("kind") if p.get("kind") in ("bug", "feature", "chore") else "bug"
        q = str(p.get("queue") or "end")
        props.append(Proposal(str(p["title"]).strip()[:150], acc[:6], pr, kd, q if QUEUE_RE.match(q) else "end"))
    s = lambda k, d="": re.sub(r"\s+", " ", str(data.get(k) or d)).strip()  # noqa: E731
    return Plan(s("conclusion"), s("what_happened"), s("todo_for_alex", "不用你做"), s("evidence"), props)


def digest(bl, limit: int = 40) -> str:
    items = B.sort_active(bl.items())[:limit]
    return "\n".join(f"{i.id} {i.priority}/{i.status} {i.title[:60]}" for i in items) or "(无)"


def scrub(text: str) -> str:
    """Redact a single line + keep head/tail when over-long (see mask)."""
    return _cap(mask(text))


def _cap(text: str) -> str:
    return text if len(text) <= LINE_CAP else text[:120] + " … " + text[-280:]


def _mask_headers(text: str) -> str:
    """Mask Cookie / Authorization headers by value grammar: on the header line mask only the value (a=1; b=2 / scheme +
    credential) and keep the trailing error; a following indented line is fully masked if the header is unfinished
    (empty value or ending in ; ,), otherwise only a cookie-value-like prefix is masked (a=1 with "=", or a single token
    filling the line).
    ⛔ Continuation is not decided by the previous line's punctuation (` b=2` after `Cookie: a=1` is still masked);
    ⛔ stack-trace lines (`  at f (x.js:1)`, `  File "..."`) are not swallowed as continuations."""
    out, cont, open_ = [], False, False
    for line in text.split("\n"):
        if cont and line[:1] in (" ", "\t") and line.strip():
            ind = line[: len(line) - len(line.lstrip())]
            m = CONT_RE.match(line)
            v = m.group("v") if m else ""
            if open_:
                out.append(ind + "***")
                open_ = line.rstrip().endswith(_OPEN)
                continue
            if v and ("=" in v or v.strip() == line.strip()):
                rest = line[m.end():]
                if rest[:1].strip() or CHAIN_RE.search(rest):     # same rule as the header line: unparseable / trailing `, k=` chain -> mask the whole line
                    rest = ""
                out.append(ind + "***" + rest)
                open_ = not rest.strip() and v.rstrip().endswith(_OPEN)
                continue
        cont = open_ = False
        def sub(x):
            nonlocal cont, open_
            cont = True
            if x.group("sk") is not None:
                v, pre = x.group("sv"), x.group("sk")
            elif x.group("ck") is not None:
                v, pre = x.group("cv") or "", x.group("ck")
            else:
                v, pre = x.group("av") or "", x.group("ah")
            bad = x.group("bad") or ""
            rest_empty = not line[x.end():].strip()
            scheme_only = x.group("ah") is not None and len(v.split()) == 1   # `Authorization: Bearer` with the credential folded to the next line
            open_ = rest_empty and not bad and (not v.strip() or scheme_only or v.rstrip().endswith(_OPEN))
            return pre + ("***" if v or bad else "")
        out.append(HDR_RE.sub(sub, line))
    return "\n".join(out)


def mask(text: str) -> str:
    """Redact (no truncation): Cookie / Authorization headers are handled across lines (folded continuations, see
    _mask_headers); all other shapes line by line.
    ⛔ Never run them on the whole text: mainsession's `key[=\\s:]+\\S+` would cross a newline and mask the next ERROR.
    Private key blocks are masked whole first."""
    text = PEM_RE.sub("***私钥***", text)
    return "\n".join(_mask_line(x) for x in _mask_headers(text).split("\n"))


def _mask_line(text: str) -> str:
    """Single line: JSON-style "token": "...", cookie= / pwd= / session=, JWT, Basic / Bearer, then mainsession's shapes
    (key=... / token shapes)."""
    text = MS._URL_PASS_RE.sub(lambda m: m.group(1) + "***" + m.group(2), text)     # postgres://u:password@host
    text = JSON_SECRET_RE.sub(lambda m: m.group(1) + '"***"', text)
    text = TEXT_SECRET_RE.sub(lambda m: m.group(1) + "***", text)
    text = AUTH_SCHEME_RE.sub(lambda m: m.group(1) + " ***", JWT_RE.sub("***", text))
    for rx in MS._SECRET_RES:                             # same shapes as mainsession.redact, but no truncation here (redact first, then cap)
        text = rx.sub(lambda m: m.group(1) + "***", text)
    return MS._TOKEN_SHAPE_RE.sub("***", text)


def _tail(path: Path, n: int, clean: bool = True) -> list[str]:
    """Last n lines of a file (reads only the last TAIL_BYTES; clean = redact the whole chunk, then cap each line at 400
    chars; history must be JSON-parsed before redaction). Missing / unreadable propagates; the caller reports it."""
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        raw = fh.read().decode("utf-8", "replace")
    lines = (mask(raw) if clean else raw).splitlines()  # redact the whole chunk before splitting: folded header continuations need their header
    if size > TAIL_BYTES and lines:
        if len(lines) > 1:
            lines = lines[1:]                             # drop the partial line at the cut
        else:
            lines = ["…" + lines[0]]                      # the chunk is the tail of one huge line: keep it (the latest error is often at the end)
    return [_cap(x) if clean else x for x in lines[-n:] if x.strip()]


def _hist(sd: Path, n: int, item: str = "") -> list[str]:
    """Tail of the dispatch history (optionally one item only) -> lines "time item result detail"; non-JSON lines verbatim (redacted).
    With dispatch state in the DB, read `dispatch_history` (same on any host), else history.jsonl."""
    if (st := D.state_store()) is not None:
        return [scrub(f"{str(d.get('at', ''))[:16]} {d.get('item', '')} {d.get('result', '')} {str(d.get('detail', ''))[:300]}")
                for d in st.history(n, item)]
    out = []
    for raw in _tail(sd / "history.jsonl", 400 if item else n, clean=False):
        try:
            d = json.loads(raw)
            line = f"{str(d.get('at', ''))[:16]} {d.get('item', '')} {d.get('result', '')} {str(d.get('detail', ''))[:300]}"
        except (ValueError, AttributeError):
            d, line = None, raw
        if item and (d.get("item") if isinstance(d, dict) else (item if item in raw else "")) != item:
            continue
        out.append(scrub(line))
    return out[-n:]


def _section(title: str, fn, cap: int, newest_last: bool = False) -> str:
    """One evidence section; over cap, log sections (newest_last) keep the newest tail, detail sections keep the head."""
    try:
        body = fn()
        if len(body) > cap:
            body = "…(前面截断)\n" + body[-cap:] if newest_last else body[:cap] + "\n…(截断)"
    except FileNotFoundError:
        return f"【{title}】(没有这个文件)"
    except (OSError, ValueError, LookupError, AttributeError, RuntimeError) as e:   # unreadable (file / DB offline / unknown id): report it, do not abort the analysis
        return f"【{title}】(读不到:{type(e).__name__})"
    return f"【{title}】\n{body or '(空)'}"


def mentioned_ids(*texts: str) -> list[str]:
    """Backlog ids deduplicated in order of appearance (the owner's message first, then the whole thread)."""
    out: list[str] = []
    for t in texts:
        for m in GB_RE.findall(t or ""):
            if m not in out:
                out.append(m)
    return out


def _item_detail(bl, iid: str, sd: Path | None) -> str:
    it = bl.get(iid)
    acc = ";".join(it.acceptance or []) or "(无)"
    lines = [scrub(f"{it.id} {it.priority}/{it.status} [{it.kind},{it.expert}] {it.title}"), f"验收:{scrub(acc[:600])}"]
    if it.notes:
        lines.append(f"备注:{scrub(' '.join(it.notes.split()))}")
    if it.evidence:
        lines.append(f"证据:{scrub(' '.join(it.evidence.split()))}")
    lines += [f"  {e.get('at', '')[:16]} {scrub(str(e.get('text', ''))[:300])}" for e in it.log[-6:]]
    if sd is None:                      # dispatch / stuck records are on the dispatch host, unreachable this time
        return "\n".join([*lines, "  派活记录 / 卡住记录:(读不到:派活机连不上)"])
    try:
        hist = _hist(sd, 4, iid)
    except OSError:
        hist = []
    lines += [f"  派活记录:{x}" for x in hist]
    blk = sd / "blocked" / f"{iid}.json"
    if blk.exists():
        try:
            d = json.loads(blk.read_text(encoding="utf-8"))
            lines.append(f"  卡住记录:{str(d.get('at', ''))[:16]} {scrub(str(d.get('detail', '')))}")
        except (OSError, ValueError, AttributeError) as e:
            lines.append(f"  卡住记录:(读不到:{type(e).__name__})")
    return "\n".join(lines)


def field_evidence(question: str, ctx_text: str, bl, *, sd: Path | None = None) -> str:
    """Field evidence pre-read by code: the strong model's read tier only sees the repo (cwd), not the state-dir logs or the
    backlog DB, so code collects them into the prompt. Named items (or the dispatcher's current item if none named) get
    details + dispatch records + stuck records; the dispatch state dir's dispatch.log / tick.log / history.jsonl get
    tails. Unreadable sections are reported as such; each section is capped separately (logs keep the newest).
    These logs live on the dispatch host: elsewhere, have it collect them over ssh (never read stale local logs from before the move)."""
    ids = mentioned_ids(question, ctx_text)
    if sd is None:
        try:
            if DH.forward_alias():
                return _remote_evidence(ids, bl)
        except DH.ForwardError:
            return _unreachable_evidence(ids, bl)
    return local_evidence(ids, bl, sd or D.state_dir())


def _remote_evidence(ids: list[str], bl) -> str:
    """Run `dispatch coord field_evidence` on the dispatch host (redacted there before return); if it fails, say it is unreadable."""
    try:
        _rc, out, _err = DH.forward(["dispatch", "coord", "field_evidence", "--args", json.dumps({"ids": ids})])
        doc = json.loads(out.strip().splitlines()[-1])
        if doc.get("ok") and isinstance(doc.get("result"), str):
            return doc["result"]
    except (DH.ForwardError, ValueError, IndexError, AttributeError):
        pass
    return _unreachable_evidence(ids, bl)


def _unreachable_evidence(ids: list[str], bl) -> str:
    """Dispatch host unreachable: item details still given (shared DB); history / current item read from the DB if stored there; file logs reported unreadable, never substituted by local ones."""
    try:
        st = D.state_store()
        if not ids and st is not None:
            cur = str((st.current() or {}).get("item") or "")
            ids = [cur] if GB_RE.fullmatch(cur) else []
    except (OSError, ValueError, AttributeError, RuntimeError):
        st = None
    parts = [_section(f"排期详情 {i}", lambda i=i: _item_detail(bl, i, None), ITEM_CAP) for i in ids[:MAX_ITEMS]]
    hist, tick, log = LOG_TITLES
    parts.append(f"【{hist}】(读不到:派活机连不上)" if st is None else
                 _section(hist, lambda: "\n".join(_hist(Path(), 8)), HIST_CAP, True))     # DB mode: don't touch local files
    parts += [f"【{title}】(读不到:派活机连不上)" for title in (tick, log)]
    return "\n\n".join(parts)


def local_evidence(ids: list[str], bl, sd: Path) -> str:
    """Collect field evidence on the host holding the dispatch state; no item named -> the dispatcher's current one."""
    if not ids:
        try:
            st = D.state_store()
            cur = ((st.current() or {}).get("item") if st is not None else
                   json.loads((sd / "current.json").read_text(encoding="utf-8")).get("item")) or ""
        except (OSError, ValueError, AttributeError, RuntimeError):     # RuntimeError includes state DB unreachable (DS.StateDown)
            cur = ""
        ids = [cur] if GB_RE.fullmatch(str(cur)) else []
    parts = [_section(f"排期详情 {i}", lambda i=i: _item_detail(bl, i, sd), ITEM_CAP) for i in ids[:MAX_ITEMS]]
    hist, tick, log = LOG_TITLES
    parts += [_section(hist, lambda: "\n".join(_hist(sd, 8)), HIST_CAP, True),
              _section(tick, lambda: "\n".join(_tail(sd / "tick.log", 25)), TICK_CAP, True),
              _section(log, lambda: "\n".join(_tail(sd / "dispatch.log", 40)), LOG_CAP, True)]
    return "\n\n".join(parts)


def analyze(question: str, ctx_text: str, bl, dispatch_text: str, *, prior: Plan | None = None, revision: str = "", run=None,
            sd: Path | None = None) -> Plan | None:
    """-> Plan; None if neither strong tier produced a usable result (the caller says so honestly, ⛔ no invention).
    `run` is injectable for tests."""
    from ..agents.runner import REVIEW_CHAIN, AgentTask, run_agent
    rev = ""
    if prior and revision:
        rev = ("\n【上一版方案】" + prior.conclusion + " | " + "; ".join(p.title for p in prior.proposals) +
               f"\n【Alex 提的修改】{revision}\n请按他的修改重出方案。\n")
    task = AgentTask(name="coord-analyze", expect="json", required_keys=("conclusion", "proposals"), tools="read", cwd=REPO_ROOT,
                     timeout_sec=900, tier="review",
                     prompt=PROMPT.format(ctx=ctx_text[:12000], question=question[:600], revise=rev, digest=digest(bl),
                                          evidence=field_evidence(question, ctx_text, bl, sd=sd),
                                          dispatch=dispatch_text, maxp=MAX_PROPOSALS))
    res = (run or run_agent)(task, chain=REVIEW_CHAIN)
    return parse_plan(res.data or {}) if res.ok else None


def render(plan: Plan) -> str:
    """Plan -> plain-language Chinese text for the owner (three fixed parts + plan + question); assembled entirely in code.
    "回「X」" (reply X) promises in model fields are stripped (confirmation is only via button cards)."""
    def clean(t: str) -> str:
        return askwords.strip_asks(t)[0]
    lines = [f"结论:{clean(plan.conclusion) or '见下面的方案。'}"]
    if plan.what_happened:
        lines.append(f"发生了什么:{clean(plan.what_happened)}")
    lines.append(f"要你做什么:{clean(plan.todo) or '不用回话。'}")
    if plan.evidence:
        lines.append(f"细节:{plan.evidence}")
    if plan.proposals:
        lines.append("打算这么修(还没建单):")
        for n, p in enumerate(plan.proposals, 1):
            where = {"end": "排队末尾", "front": "插到最前"}.get(p.queue, f"插在 {p.queue[6:]} 后面")
            lines.append(f"{n}. [{p.priority}] {p.title}({where};验收:{p.acceptance[0][:50]})")
        lines.append("这么修对不对?对就点下面卡上的「确认」;要改直接说怎么改;不修点「取消」。")
    else:
        lines.append("没有需要新建的单。")
    return "\n".join(lines)
