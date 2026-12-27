# -*- coding: utf-8 -*-
""""Plain language" gate for every output to the family (system bot replies, Elsa replies, notify.owner_push bodies;
services/feishu_bot/plain.py is a thin shim over this module). Motivation: technical replies were unreadable to the owner.

Fixed three sections: conclusion (one sentence) / what happened / what you need to do; total <= MAX_LINES lines;
details (files / commands / ids) at most one trailing line.
Never in a reply: internal process (reviewer / Qwen / Codex / reviewer quotes), GHSA / PYSEC ids, paths, function
names - least of all in the conclusion. All criteria are code (`problem`); failing -> a model rewrites per the
criteria (via the runner) -> still failing -> code template fallback.

The regex word lists, section headings, rewrite prompts and fallback templates here operate on / produce the
Chinese replies the family reads, so they are Chinese by design. Reason strings returned by the judges are fed
back into the Chinese rewrite prompt, so they are Chinese too.
"""
from __future__ import annotations

import re

MAX_LINES = 8
HEADS = ("结论", "发生了什么", "要你做什么")
HEAD_RE = re.compile(r"^\s*[【\[]?\s*(结论|发生了什么|要你做什么)\s*[】\]]?\s*[::]?\s*(.*)$")
DETAIL_RE = re.compile(r"^\s*(细节|详情)\s*[::]")
# Internal-process words: forbidden anywhere
INTERNAL_RE = re.compile(r"审稿|Qwen|qwen|Codex|codex|最后一版|reviewer|unconverged")
# Technical identifiers: forbidden in the three sections (allowed only in the trailing "details" line)
JARGON_RE = re.compile(r"GHSA-|PYSEC-|CVE-\d|(?:^|[\s(])(?:~|/)[\w.\-]+/[\w./\-]+|\b[\w\-]+\.(?:py|toml|jsonl|json|md|sh|log|txt)\b|\b\w+\(\)|`"
                       # internal code names (snake_case identifiers like service_stale) and commit / version hashes
                       # are not exposed either; \b fails next to CJK, so use ASCII lookarounds; ticket ids bl-xxxxxxxx
                       # are preceded by "-" and do not count as hashes
                       r"|(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?![A-Za-z0-9_])"
                       # absolute paths right after full-width punctuation, and relative paths (bin/gideon-dev);
                       # ASCII only, so Chinese "on/off" (开/关) does not count
                       r"|(?<![A-Za-z0-9_.~\-])~?/?[A-Za-z0-9_.\-]+/[A-Za-z0-9_./\-]+"
                       r"|(?<![A-Za-z0-9\-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![A-Za-z0-9])")

# Clickable links are not technical identifiers: allowed verbatim in the three sections. Rewrites must not add or
# change links (`facts_problem`); lost ones are restored at the end by `keep_links`; the template fallback strips URLs
# entirely (never half of one) and keep_links restores them too.
URL_RE = re.compile(r"https?://[^\s<>\"'\[\]{}\u3000-\u9fff\uff00-\uffef]+")


def urls(text: str) -> list[str]:
    """URLs in the text (trailing punctuation and unbalanced ")" stripped), deduped in order of appearance."""
    out = []
    for u in URL_RE.findall(text or ""):
        if ")(" in u:                 # Markdown link followed by a half-width parenthetical "[text](url)(note)": URL ends at ")"
            u = u[:u.index(")(") + 1]
        u = u.rstrip(".,;:!?(")
        while u.endswith(")") and u.count("(") < u.count(")"):
            u = u[:-1].rstrip(".,;:!?")
        if u not in out:
            out.append(u)
    return out


# Internal sentinel (Chinese placeholder reply); never sent as-is, `gate` replaces it with a real-content template.
FALLBACK = ("结论:这条我还没查清楚,先不下结论。\n"
            "发生了什么:我整理出来的回答太技术,没法让你一眼看懂,所以先不贴出来。\n"
            "要你做什么:再问我一次,我换个说法重答;不用你做别的。")


def split(text: str) -> tuple[dict[str, str], str]:
    """-> ({section name: content}, details line). Content outside any section goes under the empty name ""."""
    secs: dict[str, list[str]] = {}
    cur, detail = "", ""
    for ln in (text or "").splitlines():
        if not ln.strip():
            continue
        if DETAIL_RE.match(ln):
            detail = ln.strip()
            continue
        m = HEAD_RE.match(ln)
        if m:
            cur = m.group(1)
            secs.setdefault(cur, [])
            if m.group(2).strip():
                secs[cur].append(m.group(2).strip())
        else:
            secs.setdefault(cur, []).append(ln.strip())
    return {k: "\n".join(v) for k, v in secs.items()}, detail


# Family-content pushes (child updates / school messages): the conclusion states the content directly; no
# "nothing is wrong" when nothing is wrong. Ban list and rewrite hint below are Chinese by design.
FAMILY_BAN_RE = re.compile(r"不是问题|不是故障|没有问题|没问题|没有故障|没故障|无故障|一切正常|一切都正常|运行正常|无需担心|不用担心")
FAMILY_FIX = "\n这是家人的内容(孩子动态 / 学校消息),不是系统告警:「结论」直接说内容(如「老师发了 Mia 的一张照片,她在…」),⛔ 不写「不是问题 / 不是故障 / 一切正常」,只有真故障才提故障。"


def problem(text: str, max_lines: int = MAX_LINES, *, family: bool = False) -> str | None:
    """Code check: can the owner understand this reply at a glance? OK -> None; otherwise a plain-language reason
    (fed to the rewrite). family=True (family-content pushes): also blocks phrases like "not a problem / all normal"."""
    t = (text or "").strip()
    if not t:
        return "内容为空"
    if family:
        b = FAMILY_BAN_RE.search(t)
        if b:
            return f"出现了「{b.group(0)}」:这是家人的内容不是故障报告,删掉这类话,结论直接说内容本身(谁做了什么、照片里是什么)"
    m = INTERNAL_RE.search(URL_RE.sub(" ", t))                 # reviewer / codex inside a URL does not count
    if m:
        return f"出现了内部过程字样「{m.group(0)}」,删掉,只用白话说结果"
    secs, _ = split(t)
    missing = [h for h in HEADS if not secs.get(h)]
    if missing or secs.get(""):
        return "必须固定三段,每段以「结论:」「发生了什么:」「要你做什么:」开头(没有要做的就写「不用你做」)" + (f";缺 {'、'.join(missing)}" if missing else "")
    if "\n" in secs["结论"] or len(secs["结论"]) > 80:
        return "结论只能一句话(≤80 字)"
    for h in HEADS:
        j = JARGON_RE.search(URL_RE.sub(" ", secs[h]))
        if j:
            return f"「{h}」段里有技术标识「{j.group(0).strip()}」(编号 / 路径 / 文件名 / 函数名),换成白话,需要的细节放进末尾一行「细节:…」"
    n = sum(1 for ln in t.splitlines() if ln.strip())
    if n > max_lines:
        return f"太长了({n} 行),总长不超过 {max_lines} 行"
    return None


# Rewrite prompt for the three-section format (Chinese: the output is read by the family).
REWRITE_PROMPT = """把下面这段回复改写成 Alex(非技术人员)一眼能看懂的话。严格按这个格式,总共不超过 6 行,不要任何多余文字:
结论:<一句话:是不是问题 / 修没修好;原文说「可能 / 最可能」的照样只说「可能」>
发生了什么:<白话,必要时给一个数字对比;专业词第一次出现换成白话,如「威胁名单」说成「坏 IP 黑名单」>
要你做什么:<具体一件事;没有就写「不用你做」>
细节:<可选,最多一行,放文件 / 命令 / 编号>
⛔ 不许出现:审稿 / Qwen / Codex 等内部过程;GHSA / PYSEC 编号、路径、函数名(只能进「细节」那行)。原回复没查清楚就如实说卡在哪、最可能是什么;⛔ 不向他要材料;原回复有答案就保留答案,⛔ 别改写成「还没查清楚」。⛔ 原文是猜测(可能 / 最可能 / 或者)就别写成定论:不许加「查清楚了 / 确定是 / 排除了 / 不是 X 的问题」这类原文没有的断言。
原回复里的链接(http 开头)要 Alex 点的,原样抄进「要你做什么」,其余放「细节」;⛔ 改动 / 截短 / 编造链接。
{fix}
【原回复】
{text}
"""


TICKET_RE = re.compile(r"bl-[0-9a-f]{8}")
# Phrases of certainty: a rewrite may not add them if the original lacks them (a rewrite once turned a three-way
# guess into "confirmed, the phone is fully disconnected, not a network problem"; the real cause was a server restart).
# Preceded by a negation (不 / 没 / 未 / 无法 / 不能 / 难以: not / unable / hard to) they do not count: "不确定是" ("not sure it is") is not a claim of certainty.
CERTAIN_RE = re.compile(r"(?<![不没未难])(?<!无法)(?<!不能)(?<!难以)(?:查清楚了|已经查清|已查清|查明了|已查明|确定是|肯定是|可以确定|已排除|排除了|完全断开"
                        r"|不是[^。,,;;\n]{1,12}本身的问题)")
NUM_RE = re.compile(r"\d[\d,]*\d(?:\.\d+)?")      # numbers with 2+ digits (amounts / counts / times); single digits are too common to check


def facts_problem(orig: str, new: str, *, nums: bool = True) -> str | None:
    """A rewrite may only rephrase, never add or drop facts (a rewrite once dropped a ticket id and invented a claim):
    all ticket ids of the original must remain, and no new ticket ids / numbers with 2+ digits may appear
    (nums=False checks ticket ids only). OK -> None; otherwise a plain-language reason (fed to the next tier)."""
    added = sorted({m.group(0) for m in CERTAIN_RE.finditer(new or "")} - {m.group(0) for m in CERTAIN_RE.finditer(orig or "")})
    if added:
        return f"加了原文没有的定论「{added[0]}」:原文是猜测就只说「可能」,⛔ 写成查清楚了"
    o, n = set(TICKET_RE.findall(orig or "")), set(TICKET_RE.findall(new or ""))
    if o - n:
        return f"丢了排期号 {'、'.join(sorted(o - n))}:原样保留在「要你做什么」里"
    if n - o:
        return f"多出了原文没有的排期号 {'、'.join(sorted(n - o))}:只能用原文里的事实"
    extra_url = [u for u in urls(new) if u not in urls(orig)]
    if extra_url:
        return f"多出了原文没有的链接 {extra_url[0][:80]}:链接只能原样抄原文的,⛔ 改动或编造"
    if not nums:
        return None
    have = {x.replace(",", "") for x in NUM_RE.findall(URL_RE.sub(" ", orig or ""))}
    extra = sorted({x.replace(",", "") for x in NUM_RE.findall(URL_RE.sub(" ", new or ""))} - have)   # digits inside URLs are not facts (links checked separately)
    if extra:
        return f"多出了原文没有的数字 {'、'.join(extra[:3])}:只能用原文里的事实,⛔ 自己补"
    return None


def plainify(text: str, *, rewrite=None, max_lines: int = MAX_LINES, family: bool = False, check=None,
             judge=None, prompt: str = "") -> str:
    """Pass if OK; else rewrite(prompt) -> re-judge -> still failing gives FALLBACK (an **internal sentinel**, never sent
    as-is; external callers use `gate`, which replaces FALLBACK with a real-content template). rewrite raising or
    returning empty = that attempt failed.
    A `tiered` rewrite (default_rewrite) escalates models: each attempt starts at the tier **after** the one used last
    (Qwen fails -> Codex -> Claude), once per tier; a plain function (unit tests): at most 2 attempts. Each attempt gets
    the original + the previous problem.
    check(draft) -> None / reason: the caller's own fact check; failing also escalates.
    judge / prompt: swap the format criteria and rewrite prompt (Q&A format `answer_problem` / `ANSWER_PROMPT`);
    default is the three-section format."""
    judge = judge or (lambda x: problem(x, max_lines, family=family))
    prompt_t = prompt or REWRITE_PROMPT
    prob = judge(text) or (check(text) if check else None)
    if prob is None:
        return text.strip()
    if rewrite is None:
        return FALLBACK
    tiered = bool(getattr(rewrite, "tiered", False))
    tiers = int(getattr(rewrite, "tiers", 3))      # number of tiers = runner standard chain length (no reordering here)
    start, last = 0, ""
    for _ in range(tiers if tiered else 2):
        if tiered and start >= tiers:
            break
        fix = f"上一版的问题:{prob}" + (FAMILY_FIX if family else "")
        if last:
            fix += f"\n上一版(不合格,⛔ 别照抄):{last[:600]}"
        try:
            ask = prompt_t.format(text=text[:3000], fix=fix)
            new = ((rewrite(ask, start) if tiered else rewrite(ask)) or "").strip()
        except Exception:  # noqa: BLE001 - rewrite failed: try next / fallback, never dump the original on the user
            new = ""
        if tiered:   # the tier actually used (runner may degrade); next attempt starts after it; all failed = out of range
            start = max(start, int(getattr(rewrite, "tier", start))) + 1
        if not new:
            continue
        p2 = judge(new) or facts_problem(text, new) or (check(new) if check else None)
        if p2 is None:
            return new
        last, prob = new, p2
    return FALLBACK


def default_rewrite():
    """Rewrite function via the unified runner, tiered: `go(prompt, start)` uses the current order `active_chain()[start:]` and records the tier that
    answered in `go.tier` (all failed -> len(CHAIN)); plainify then starts the next attempt at a stronger tier (claude before agy until month end)."""
    from gideon.agents.runner import CHAIN

    order: list = []

    def go(prompt: str, start: int = 0) -> str:
        from gideon.agents.modelprefs import Chain
        from gideon.agents.runner import AgentTask, active_chain, run_agent
        if not start or not order:      # retries within one round slice the same order (gift credit running out / appearing midway would make index slicing skip a tier)
            order[:] = active_chain(CHAIN)
        chain = Chain(order[start:], fixed=True)     # use the current order as is (a slice that loses the marker gets reordered)
        go.tier = len(order)
        if not chain:
            return ""
        r = run_agent(AgentTask(name="sysbot-plain", prompt=prompt, expect="text", tools="none", timeout_sec=240), chain=chain)
        if r.ok and r.backend in chain:
            go.tier = order.index(r.backend)
            return r.text
        return ""
    # Limit: with gift credit there is one extra tier at the front of the chain; calls beyond the real chain length return empty without calling a model
    go.tiered, go.tier, go.tiers = True, 0, len(CHAIN) + 1
    return go


OFF_ENV = "GIDEON_PLAIN"          # =off disables the gate (unit tests only; unset in production)


def enabled() -> bool:
    import os
    return os.environ.get(OFF_ENV, "").lower() != "off"


def _clean(x: str, family: bool = False) -> str:
    """Strip technical identifiers / internal words (for family content also "not a problem" phrases), repeating until
    stable (removing one span may create a new match)."""
    t = " ".join(URL_RE.sub(" ", x or "").split())          # drop URLs entirely (never leave half an https:/); keep_links restores them
    for _ in range(5):
        n = INTERNAL_RE.sub("", JARGON_RE.sub("", t))
        if family:
            n = FAMILY_BAN_RE.sub("", n)
        n = re.sub(r"\s{2,}", " ", n).strip()
        if n == t:
            break
        t = n
    return t


# Chinese cue words for action items / imperatives (parse Chinese replies; Chinese by design).
ACTION_RE = re.compile(r"(?:建议|要你做什么|请你|需要你)\s*[::]\s*(.+)")


def _todo(body: str, family: bool) -> str:
    """Action needed? Take the first substantive "建议:… / 要你做什么:…" ("suggestion: / what you need to do:") from the original (skip "see xxx" references);
    none = nothing to do."""
    for ln in (body or "").splitlines():
        m = ACTION_RE.search(ln)
        if not m:
            continue
        a = _clean(m.group(1), family)
        if a and not re.match(r"^见\s*\S{0,12}\s*的?处理建议", a) and a not in ("无需处理", "无"):
            return "建议你:" + a[:100]
    # Unlabelled imperatives ("please restart the device now", "you need to tap allow") also count; never turn them into "nothing to do"
    for sent in re.split(r"[。!?!?;;\n]", body or ""):
        m = IMPERATIVE_RE.search(sent)
        if m:      # start a bit before the imperative word so a trailing instruction in a long sentence is kept
            a = _clean(sent[max(0, m.start() - 10):], family)
            if a:
                return "要你做:" + a[:160]
    return "不用你做,有需要我会另说。"


IMPERATIVE_RE = re.compile(r"请(?:你|立即|尽快|马上|先|在|到|把|去|检查|确认|重启|打开|关闭|更新|登录|点)|需要你|务必|尽快|立即|马上去")


def template(title: str, body: str, *, family: bool = False, fallback: str = "") -> str:
    """Code template fallback (pushes / bot replies): **never returns FALLBACK** (always send something useful).
    (1) Use the caller's `fallback` (code-built plain content) if it passes;
    (2) generic assembly: conclusion = title; what happened = body without identifiers; what to do = the original's
        suggestion or "nothing to do"; details = one cleaned line of the original;
    (3) still failing -> drop details / shorten; the last resort uses only code-written text + title, always three sections."""
    if fallback and problem(fallback.strip(), family=family) is None:
        return fallback.strip()
    secs, _d = split(body)
    rest = " ".join(v for k, v in secs.items() if k not in ("结论", "要你做什么"))
    # Conclusion: the original's own conclusion section if present (bot replies often fail only on one section);
    # else the title; else the first sentence of the body
    first = re.split(r"[。!?!?\n]", _clean(rest or body, family) or "")[0]
    t = (_clean(secs.get("结论", ""), family) or _clean(title, family) or first)[:60] or "有一条新通知"
    what = _clean(_clean(rest or body, family)[:120], family) or "没有更多说明"
    todo = (_clean(secs.get("要你做什么", ""), family)[:100] or _clean(_todo(body, family), family)
            or "不用你做,有需要我会另说。")
    detail = _clean(_clean(body, family)[:160], family)
    base = f"结论:{_clean(t, family) or '有一条新通知'}\n发生了什么:{what}\n要你做什么:{todo}"
    for out in ((base + f"\n细节:{detail}") if detail and detail != what else base, base,
                f"结论:{_clean(t, family) or '有一条新通知'}\n发生了什么:{what[:60] or '没有更多说明'}\n要你做什么:不用你做,有需要我会另说。"):
        if problem(out, family=family) is None:
            return out
    return "结论:有一条新通知\n发生了什么:来源的原文全是技术内容,我只能告诉你有这么一条。\n要你做什么:不用你做,有需要我会另说。"


def scrub(text: str) -> str:
    """Strip technical identifiers (paths / filenames / snake_case codes / hashes / internal words), for plain text the
    code assembles itself."""
    t = INTERNAL_RE.sub("", JARGON_RE.sub("", " ".join((text or "").split())))
    return re.sub(r"\s{2,}", " ", t).strip()


# ---- Drafts awaiting confirmation are kept verbatim ----
# Problem seen: the owner asked for a reply letter; the model answered with the full English letter, but after this
# gate only the three-section summary remained and the letter body was lost.
# Rule: if a reply contains a draft awaiting the owner's confirmation (letter / message text), the draft stays verbatim
# in the output; rewrites only touch text outside the draft and may only add, never remove.
# Greeting / sign-off / cue word lists below match Chinese and English drafts (Chinese by design).
SEP_RE = re.compile(r"^\s*(?:-{3,}|—{2,}|_{3,}|\*{3,}|={3,}|~{3,})\s*$")
FENCE_RE = re.compile(r"^\s*```")
QUOTE_RE = re.compile(r"^\s*>")
GREET_RE = re.compile(r"^\s*(?:(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[^\n]{0,60}"
                      r"|[^\n]{0,12}(?:老师|您好|你好|大家好)[^\n]{0,12})$", re.I)
SIGN_RE = re.compile(r"^\s*(?:(?:—|–|--)\s*\S[^\n]{0,40}"
                     r"|(?:best|thanks|thank you|many thanks|regards|kind regards|warm regards|best regards|cheers|sincerely"
                     r"|all the best|take care)\b[^\n]{0,30}"
                     r"|(?:谢谢|多谢|感谢|祝好|此致|顺祝|辛苦了)[^\n]{0,20})$", re.I)
CN_QUOTE_RE = re.compile(r"[「“『]([^「」“”『』]{30,})[」”』]")
# Cue words outside the block mark it as a draft to be sent (separator lines / quotes alone do not count: system
# reports use separators too)
DRAFT_CUE_RE = re.compile(r"拟|草稿|稿子|回信|这样回|这样写|可以回|回老师|回她|回他|回复她|回复他|回复老师|发给|我就发|帮你发|替你发"
                          r"|代你发|要发的|发出去|发送|合不合适|合适吗|请确认|确认一下|你确认|确认后|draft", re.I)
DRAFT_MIN = 8           # a block needs at least this many non-space chars to be a draft (short messages count too)


def _blocks(lines: list[str]) -> list[tuple[int, int, str]]:
    """Candidate blocks -> [(start line, end line (exclusive), kind)]; kind fence / sep / quote / letter. Structure
    only; does not decide whether it is a draft."""
    out: list[tuple[int, int, str]] = []
    used = [False] * len(lines)

    def take(a: int, b: int, kind: str) -> None:
        if b > a and not any(used[a:b]):
            out.append((a, b, kind))
            for k in range(a, b):
                used[k] = True
    i = 0
    while i < len(lines):          # code fences
        if FENCE_RE.match(lines[i]):
            j = next((k for k in range(i + 1, len(lines)) if FENCE_RE.match(lines[k])), None)
            if j is not None:
                take(i + 1, j, "fence")
                used[i] = used[j] = True
                i = j
        i += 1
    seps = [k for k, ln in enumerate(lines) if SEP_RE.match(ln) and not used[k]]
    for a, b in zip(seps[0::2], seps[1::2]):      # between paired separator lines
        take(a + 1, b, "sep")
    i = 0
    while i < len(lines):          # quote blocks (consecutive > lines)
        if QUOTE_RE.match(lines[i]) and not used[i]:
            j = i
            while j < len(lines) and QUOTE_RE.match(lines[j]) and not used[j]:
                j += 1
            take(i, j, "quote")
            i = j
        else:
            i += 1
    i = 0
    while i < len(lines):          # letter shape: greeting line ... sign-off line (plus a short signature line right after)
        if not used[i] and GREET_RE.match(lines[i]):
            # Use the **last** sign-off in the window (a body line starting with "Thanks for..." is not the end);
            # the window stops at another block / separator / the next letter's greeting (two letters never merge)
            stop = next((k for k in range(i + 1, min(len(lines), i + 60))
                         if used[k] or SEP_RE.match(lines[k]) or GREET_RE.match(lines[k])), min(len(lines), i + 60))
            j = next((k for k in range(stop - 1, i, -1) if SIGN_RE.match(lines[k])), None)
            if j is not None:
                end = j + 1
                if end < len(lines) and 0 < len(lines[end].strip()) <= 30 and not used[end] \
                        and not DRAFT_CUE_RE.search(lines[end]) and not SEP_RE.match(lines[end]):
                    end += 1
                take(i, end, "letter")
                i = end
                continue
        i += 1
    return sorted(out)


def _letterish(block: str) -> bool:
    ls = [ln.lstrip("> ").rstrip() for ln in block.splitlines() if ln.strip().lstrip(">").strip()]
    return bool(ls) and (bool(GREET_RE.match(ls[0])) or bool(SIGN_RE.match(ls[-1])))


def drafts(text: str) -> list[str]:
    """Code check: drafts awaiting confirmation in a reply (verbatim, in order). A block = between separators / code
    fence / quote block / greeting...sign-off letter; it counts if it has >= DRAFT_MIN non-space chars and is letter-shaped
    or the sentence right before / after it has a cue (拟 / 草稿 / 回信 / 我就发 / 合不合适 / 请确认...: proposed / draft / reply /
    I'll send / OK? / please confirm).
    Long Chinese-quoted sentences (>= 30 chars) outside blocks need a cue on the same line."""
    lines = (text or "").splitlines()
    if not any(ln.strip() for ln in lines):
        return []
    blocks = _blocks(lines)
    inside = {k for a, b, _ in blocks for k in range(a, b)}

    def near_cue(a: int, b: int) -> bool:
        """Cues are checked only in the sentence right before / after the block (outside blocks, non-empty, not a
        separator); a "send" mentioned anywhere else must not count."""
        def first(rng):
            for k in rng:      # skip blank / separator / fence lines; stop at another block (never borrow the previous draft's cue)
                if k in inside:
                    return ""
                if lines[k].strip() and not SEP_RE.match(lines[k]) and not FENCE_RE.match(lines[k]):
                    return lines[k]
            return ""
        return bool(DRAFT_CUE_RE.search(first(range(a - 1, -1, -1))) or DRAFT_CUE_RE.search(first(range(b, len(lines)))))
    res: list[tuple[int, str]] = []
    for a, b, kind in blocks:
        body = "\n".join(lines[a:b]).strip("\n")
        if len("".join(body.split())) >= DRAFT_MIN and (kind == "letter" or _letterish(body) or near_cue(a, b)):
            res.append((a, body))
    for k, ln in enumerate(lines):     # messages in Chinese quotes: cue on the same line outside the quote, or (quote-led line) the previous non-empty line
        if k in inside:
            continue
        prev = next((lines[q] for q in range(k - 1, -1, -1) if lines[q].strip()), "")
        for m in CN_QUOTE_RE.finditer(ln):
            lead = not ln[:m.start()].strip()
            if DRAFT_CUE_RE.search(ln[:m.start()] + ln[m.end():]) or (lead and (k - 1) not in inside and DRAFT_CUE_RE.search(prev)):
                res.append((k, m.group(0)))
    return [body for _k, body in sorted(res, key=lambda x: x[0])]


def _norm(x: str) -> str:
    return "\n".join(ln.rstrip() for ln in (x or "").strip().splitlines())


def drafts_problem(orig: str, out: str) -> str | None:
    """Exit check: is every draft of the original verbatim in the output? OK -> None; lost -> plain-language reason."""
    lost = [d for d in drafts(orig) if _norm(d) not in _norm(out)]
    return f"丢了要你确认的草稿原文({len(lost)} 段):草稿必须逐字给出,不许只写摘要" if lost else None


def keep_drafts(orig: str, out: str) -> str:
    """Exit fallback: drafts missing from out are appended verbatim (a separator line above and below); add only."""
    lost = [d for d in drafts(orig) if _norm(d) not in _norm(out)]
    if not lost:
        return out
    tail = "\n\n".join(f"---\n{d}\n---" for d in lost)
    return f"{out.rstrip()}\n\n{tail}" if (out or "").strip() else tail


def _strip_drafts(text: str, ds: list[str]) -> str:
    """Text left after removing drafts (and the separators / fences / empty quotes around them), for the plain gate."""
    t = text
    for d in ds:
        t = t.replace(d, "", 1)
    t = "\n".join(ln for ln in t.splitlines() if not SEP_RE.match(ln) and not FENCE_RE.match(ln))
    t = re.sub(r"[「“『]\s*[」”』]", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def unverified(answer: bool) -> str:
    """What to say truthfully when neither the rewrite nor the template passes the caller's `check` (never post an unverified draft)."""
    if answer:
        return ("# 这次没整理出核得过的回答\n查到的内容没能整理成跟原文对得上的版本,先不乱说。换个问法,或点编号让我细查。")
    return ("结论:这次的回答没整理出核得过的版本。\n发生了什么:改写后的说法跟原文对不上,我没把它发出来。\n"
            "要你做什么:换个问法再问我一次。")


def gate(text: str, *, title: str = "", rewrite=None, family: bool = False, fallback: str = "", check=None,
         unverified: str = "") -> str:
    """Unified exit (criteria / rewrite / fallback in `_gate`). If the reply contains drafts (`drafts`), only the text
    outside them goes through the gate and the drafts are appended verbatim (a draft must never be reduced to a
    summary); finally `keep_drafts` re-checks and restores anything lost."""
    if not enabled() or not (text or "").strip():
        return text
    ds = drafts(text)
    if not ds:
        return _gate(text, title=title, rewrite=rewrite, family=family, fallback=fallback, check=check, unverified=unverified)
    rest = _strip_drafts(text, ds)
    head = _gate(rest, title=title, rewrite=rewrite, family=family, fallback=fallback or DRAFT_FALLBACK, check=check,
                 unverified=unverified) if rest else ""
    return keep_drafts(text, _ask_confirm(head))


# Chinese templates used when a reply carries a draft (read by the family).
DRAFT_TODO = "看一下下面的草稿,要改直接说;要发就说一声,发之前会出确认卡。"
DRAFT_FALLBACK = "结论:草稿拟好了,原文在下面。\n发生了什么:按你说的拟了要发的内容,原文逐字附在下面。\n" + \
    f"要你做什么:{DRAFT_TODO}"


def _ask_confirm(head: str) -> str:
    """A draft always means something for the owner to do: a "nothing to do" line from the rewrite / template is
    replaced with "review the draft ..." (decided in code, not by prompt)."""
    out = []
    for ln in (head or "").splitlines():
        m = HEAD_RE.match(ln)
        if m and m.group(1) == "要你做什么" and (not m.group(2).strip() or m.group(2).strip().startswith("不用你做")):
            ln = f"要你做什么:{DRAFT_TODO}"
        out.append(ln)
    return "\n".join(out)


def _gate(text: str, *, title: str = "", rewrite=None, family: bool = False, fallback: str = "", check=None,
          unverified: str = "") -> str:
    """Unified exit (push bodies / Elsa / system bot replies): pass if OK; else tiered model rewrite (Qwen -> Codex ->
    Claude; rewrite None = default runner) -> still failing -> template (using the caller's plain `fallback` first).
    Never posts the raw technical text; never returns the FALLBACK placeholder. Rewrites that add/drop facts
    (`facts_problem`) are rejected; ticket ids lost from the final text are restored into the details / to-do line
    (`keep_tickets`). Returns the input unchanged when disabled (unit tests)."""
    if not enabled() or not (text or "").strip():
        return text
    if problem(text, family=family) is None and not (check and check(text)):
        return text.strip()
    out = plainify(text, rewrite=default_rewrite() if rewrite is None else rewrite, family=family, check=check)
    out = template(title, text, family=family, fallback=fallback) if out == FALLBACK else out
    return _verified(text, keep_links(text, keep_tickets(text, out)), out, check, unverified, fallback)


def _verified(orig: str, final: str, out: str, check, unverified: str, code: str = "") -> str:
    """What is actually sent also passes the caller's check (template fallback included): fails after restoring links / ticket ids -> send without them; still fails ->
    send the caller's code answer if it passes as is (don't lose guidance such as "ask again with the right URL"); nothing passes -> say so truthfully.
    If the original is itself a code answer (`code`) send it as is (never a reworked template): it was assembled from the database. Caller gave no `unverified` = no check."""
    if not (unverified and check and check(final)):
        return final
    if not check(out):
        return out
    if code and not check(code):
        return code.strip()
    return orig.strip() if code and orig.strip() == code.strip() else unverified


def keep_links(orig: str, out: str) -> str:
    """Links of the original lost by rewrite / template are appended verbatim as a final "链接:…" (links) line (spaces around
    the URL so Feishu renders it clickable)."""
    lost = [u for u in urls(orig) if u not in urls(out)]
    return f"{out}\n链接: " + " ".join(lost) if lost else out


def keep_tickets(orig: str, out: str) -> str:
    """Template shortening / the caller's fallback may drop ticket ids of the original: append a "细节:排期 …" ("details: tickets") line
    (replacing the old details line); if that exceeds the line limit, merge into the to-do line (never fall back to the
    technical original). Only ticket ids are checked: fallback is code-built real content, its numbers may be new."""
    if not set(TICKET_RE.findall(orig or "")) - set(TICKET_RE.findall(out or "")):
        return out
    body = "\n".join(ln for ln in out.splitlines() if not DETAIL_RE.match(ln))
    # The old details line is replaced, so its ticket ids must be restored too (compute what is missing from the body without it)
    keep = sorted(set(TICKET_RE.findall(orig or "")) | set(TICKET_RE.findall(out or "")))
    lost = [t for t in keep if t not in body]
    fixed = f"{body}\n细节:排期 {'、'.join(lost)}"
    if problem(fixed) is None:
        return fixed
    # One more line exceeds the limit: merge into the to-do line (same line count; ticket ids are not technical identifiers);
    # never fall back to the original (it would leak technical identifiers)
    return "\n".join(f"{ln};排期 {'、'.join(lost)}" if HEAD_RE.match(ln) and HEAD_RE.match(ln).group(1) == "要你做什么" else ln
                     for ln in body.splitlines())


# ---- Q&A format ----
# A Q&A answer is not an alert: no three-section format, no "details" folding (an extra click for the reader), no "not a
# fault" when nothing is wrong. Format = first line `# title` (content summary, used as the card title) + a summary
# paragraph + `## subheading` sections with details, all expanded. Alerts / system notices still use `gate`.
TITLE_RE = re.compile(r"^\s{0,3}#\s+(.+?)\s*#*\s*$")
SUBHEAD_RE = re.compile(r"^\s{0,3}#{2,6}\s+\S")
LIST_RE = re.compile(r"^\s*(?:[-*+•]|\d{1,2}[.、)])\s+")
# Only blocks volunteered "no fault" remarks; "backups are running fine" may be exactly the answer (when asked whether backups are OK), so it is not blocked
NOFAULT_RE = re.compile(r"不是故障|没有故障|没故障|无故障|不是(?:系统)?问题")
DATE_RE = re.compile(r"(?<![A-Za-z0-9_/])\d{1,4}/\d{1,2}(?:/\d{1,4})?(?![A-Za-z0-9_/])")   # 12/8, 2026/12/08 are dates, not paths
GENERIC_TITLE_RE = re.compile(r"^\s*(?:Elsa|Gideon|Alex|Sam|回复|答复|回答|结论|说明|消息|通知|详情|细节)\s*$", re.I)
#: leading salutation ("Alex, let me ..."): the title is cut after it
SALUTE_RE = re.compile(r"^(?:Alex|Sam|你好|您好|好的)\s*[,,、!!::]\s*", re.I)
SUMMARY_MIN_LINES = 4      # require a leading summary paragraph only when the body (minus title) exceeds this; short answers are exempt
TITLE_MAX = 24
ANSWER_DETAIL_RE = re.compile(r"^\s*(细节|详情)\s*[::]\s*(.*)$")
#: item ids of deal answers 〔O12〕〔M3〕 (stripped from card titles; "细节:〔O12〕link" is recognized as a source line)
CITE_RE = re.compile(r"[〔【]\s*[OM]\d{1,12}\s*[〕】]")


def _answer_plain(t: str) -> str:
    """Mask URLs and dates before checking for identifiers (URLs are wanted clickable links; 12/8 is not a path)."""
    return DATE_RE.sub(" ", URL_RE.sub(" ", t or ""))


def answer_problem(text: str, *, keep_nofault: bool = False) -> str | None:
    """Code check: is this a valid Q&A reply? OK -> None; otherwise a plain-language reason (fed to the rewrite).
    keep_nofault: in system bot threads "is it a fault" is the question itself, so "不是故障" (not a fault) is not blocked."""
    t = (text or "").strip()
    if not t:
        return "内容为空"
    plain = _answer_plain(t)
    m = INTERNAL_RE.search(plain)
    if m:
        return f"出现了内部过程字样「{m.group(0)}」,删掉,只用白话说结果"
    lines = [ln for ln in t.splitlines() if ln.strip()]
    if any(HEAD_RE.match(ln) for ln in lines):
        return "这是回答问题,不是告警:⛔ 用「结论 / 发生了什么 / 要你做什么」三段;改成先一段话总结,再用 ## 小标题分段写细节"
    if any(ANSWER_DETAIL_RE.match(ln) for ln in lines):
        return "⛔ 写「细节:」行(会被折叠,要多点一下才看得到):细节直接用 ## 小标题分段写出来"
    b = None if keep_nofault else NOFAULT_RE.search(plain)
    if b:
        return f"出现了「{b.group(0)}」:没故障就不提故障,直接回答问题"
    j = JARGON_RE.search(plain)
    if j:
        return f"有技术标识「{j.group(0).strip()}」(编号 / 路径 / 文件名 / 函数名),换成白话"
    body = lines[1:] if lines and TITLE_RE.match(lines[0]) else lines
    if len(body) > SUMMARY_MIN_LINES and (SUBHEAD_RE.match(body[0]) or LIST_RE.match(body[0]) or body[0].lstrip().startswith("|")):
        return "先用一段话总结答案,再分段写细节(现在一上来就是小标题 / 列表 / 表格)"
    return None


# Rewrite prompt for the Q&A format (Chinese: the output is read by the family).
ANSWER_PROMPT = """把下面这段回复改写成回答 Alex 问题的格式(他不是技术人员)。严格按这个格式,不要任何多余文字:
# <标题:几个字到一句话,概括这条回答说的事,如「给 EXS 捐款的两种办法」;⛔ 写 Elsa / 回复 / 结论>
<一段话总结答案,两三句>
## <小标题>
<这一部分的细节>
(按需要再加几个 ## 小节;简单的问题只要标题 + 一段话)
⛔ 不许:「结论 / 发生了什么 / 要你做什么」三段式;「细节:」行;没故障时说「不是故障 / 不是问题 / 一切正常」;审稿 / Qwen / Codex 等内部过程;路径、文件名、函数名、编号。
原回复里的链接(http 开头)原样保留,写成 [文字](地址);来源链接可以放最后一行「来源:…」;⛔ 改动 / 截短 / 编造链接;〔O12〕〔M3〕这类编号原样保留。原回复有答案就保留答案,⛔ 写成「还没查清楚」;原文是猜测就只说「可能」。
{fix}
【原回复】
{text}
"""


def answer_template(text: str, *, keep_nofault: bool = False) -> str:
    """Code fallback when all rewrites fail (never the three-section format, never a placeholder): section labels become
    plain paragraphs (a "要你做什么:不用你做" "to do: nothing" line is dropped), "细节:" (details) lines become an expanded "## 细节" section,
    "not a fault" clauses are removed, internal words / identifiers stripped (URLs and dates masked)."""
    out: list[str] = []
    for ln in (text or "").splitlines():
        m = HEAD_RE.match(ln)
        if m:
            c = m.group(2).strip()
            if m.group(1) == "要你做什么":
                if not c or c.startswith("不用你做"):
                    continue
                c = "要你做的:" + c
            ln = c
            if not ln:
                continue
        d = ANSWER_DETAIL_RE.match(ln)
        if d:
            c = d.group(2).strip()
            if CITE_RE.search(c) or urls(c):      # "细节:〔O12〕link" is a source line: write it as a "来源:" line, the deals gate still accepts it
                out.append(f"来源:{c}")
                continue
            out += ["## 细节"] + ([c] if c else [])
            continue
        out.append(ln)
    t = "\n".join(out)
    keep: list[str] = []

    def mask(mo):
        keep.append(mo.group(0))
        return f"\x00{len(keep) - 1}\x00"
    t = DATE_RE.sub(mask, URL_RE.sub(mask, t))
    if not keep_nofault:
        t = re.sub(r"[^。!?!?\n,,;;]*(?:" + NOFAULT_RE.pattern + r")[^。!?!?\n,,;;]*[。!?!?,,;;]?", _drop_nofault, t)
    t = INTERNAL_RE.sub("", JARGON_RE.sub("", t))
    t = re.sub(r"\x00(\d+)\x00", lambda mo: keep[int(mo.group(1))], t)
    t = "\n".join(re.sub(r"[ \t]{2,}", " ", ln).rstrip() for ln in t.splitlines())
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t or "这次的回答没整理出来,我换个说法再答你一次。"  # user-facing fallback (Chinese)


def _drop_nofault(mo) -> str:
    """Drop a short clause that only says "no fault"; clauses with other facts ("没有故障需要修复", "no fault needs fixing") stay intact - deleting
    just those words could invert the meaning. The judge sends kept ones back for rewrite; better to keep the phrase
    than to invert it."""
    clause = mo.group(0)
    core = NOFAULT_RE.sub("", clause)
    if len(re.sub(r"[\s。!?!?,,;;这那也都并且目前其实暂时所以因此:]", "", core)) <= 2:
        return ""
    return clause


def _answer_tickets(orig: str, out: str) -> str:
    lost = sorted(set(TICKET_RE.findall(orig or "")) - set(TICKET_RE.findall(out or "")))
    return f"{out}\n相关排期:{'、'.join(lost)}" if lost else out


def title_from(text: str) -> str:
    """Q&A card title: the first line `# title` if present (and not a generic word like "Elsa / 回复" (reply)); otherwise a
    summary cut from the first sentence (up to the first sentence end / colon; if too long, up to the first comma or
    TITLE_MAX chars). Never "Elsa". No content -> ""."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    m = TITLE_RE.match(lines[0])
    if m and not GENERIC_TITLE_RE.match(m.group(1)):
        return m.group(1).strip()[:60]
    for ln in lines[1:] if m else lines:
        s = re.sub(r"^\s*(?:#{1,6}\s+|[-*+•>]\s+|\d{1,2}[.、)]\s+)", "", ln)
        s = HEAD_RE.match(s).group(2) if HEAD_RE.match(s) else s
        s = re.sub(r"\[([^\]\n]+)\]\([^)\s]+\)", r"\1", s)
        s = SALUTE_RE.sub("", CITE_RE.sub("", URL_RE.sub("", s)).replace("**", "").replace("`", "").strip())
        s = re.split(r"[。!?!?::]", s)[0].strip()
        if len(s) > TITLE_MAX:                 # too long: drop bracketed additions first (never cut inside brackets)
            s = re.sub(r"[((][^()()]*[))]", "", s).strip()
        if len(s) > TITLE_MAX:
            s = re.split(r"[,,;;]", s)[0].strip()
        if len(s) > TITLE_MAX and re.match(r"[A-Za-z0-9]{2}", s[TITLE_MAX - 1:TITLE_MAX + 1]):
            cut = s.rfind(" ", 0, TITLE_MAX)      # never cut inside an English word
            s = s[:cut] if cut > TITLE_MAX // 2 else s
        s = s[:TITLE_MAX].strip(" ,,、")
        if s and not GENERIC_TITLE_RE.match(s):
            return s
    return ""


def with_title(text: str) -> str:
    """Ensure a Q&A reply starts with `# title` (card title = content summary; derived via `title_from` if absent);
    generic titles (# Elsa) are replaced."""
    t = (text or "").strip()
    if not t or not enabled():
        return text
    lines = t.splitlines()
    m = TITLE_RE.match(lines[0])
    if m and not GENERIC_TITLE_RE.match(m.group(1)):
        return t
    rest = "\n".join(lines[1:]).strip() if m else t
    if not m and len(lines) == 1 and len(t) <= TITLE_MAX * 2:
        return t                    # one-sentence short answer: it is its own title; do not add one (card title would equal the body)
    title = title_from(t)
    return f"# {title}\n{rest}" if title and rest else (rest or t)


DRAFT_ASK_RE = re.compile(r"确认|再发|回我|要改|合不合适|合适吗|没问题就")


def answer_gate(text: str, *, rewrite=None, check=None, fallback: str = "", keep_nofault: bool = False,
                unverified: str = "") -> str:
    """Q&A exit (Elsa replying to the family): pass if OK -> tiered model rewrite into the Q&A format -> still failing
    uses the code fallback `answer_template`; lost links / ticket ids are restored and drafts kept verbatim (as in
    `gate`). Returns the input unchanged when disabled (unit tests).
    fallback = a valid answer from the caller (deals `direct_fallback`): used when `check` rejects the code fallback's draft."""
    if not enabled() or not (text or "").strip():
        return text
    ds = drafts(text)
    if not ds:
        return _answer_gate(text, rewrite=rewrite, check=check, fallback=fallback, keep_nofault=keep_nofault, unverified=unverified)
    rest = _strip_drafts(text, ds)
    head = _answer_gate(rest, rewrite=rewrite, check=check, fallback=fallback, keep_nofault=keep_nofault,
                        unverified=unverified) if rest else ""
    if not DRAFT_ASK_RE.search(head):
        head = f"{head}\n{DRAFT_TODO}" if head.strip() else DRAFT_TODO
    return keep_drafts(text, head)


def _answer_gate(text: str, *, rewrite=None, check=None, fallback: str = "", keep_nofault: bool = False,
                 unverified: str = "") -> str:
    def judge(t: str) -> str | None:
        return answer_problem(t, keep_nofault=keep_nofault)

    def tpl(t: str) -> str:
        return answer_template(t, keep_nofault=keep_nofault)
    if judge(text) is None and not (check and check(text)):
        return text.strip()
    quick = tpl(text)        # only section labels / "细节:" / identifiers wrong: convert in code without waiting for a model round
    if judge(quick) is None and not (check and check(quick)) and facts_problem(text, quick, nums=False) is None:
        return _verified(text, keep_links(text, _answer_tickets(text, quick)), quick, check, unverified, fallback)
    prompt = ANSWER_PROMPT.replace("没故障时说「不是故障 / 不是问题 / 一切正常」;", "") if keep_nofault else ANSWER_PROMPT
    out = plainify(text, rewrite=default_rewrite() if rewrite is None else rewrite, check=check, judge=judge, prompt=prompt)
    if out == FALLBACK:
        out = tpl(text)
        if check and fallback and check(out):          # the check rejects the label-stripped draft (never post a rejected one): use the caller's valid answer
            fb = tpl(fallback)
            if not check(fb):
                return fb                              # don't append the old draft's links again (other items' unnumbered links would fail the same gate)
    return _verified(text, keep_links(text, _answer_tickets(text, out)), out, check, unverified, fallback)


# Mentions of a website / page / form need a clickable link: if the reply tells the owner to go do something on a web
# page ("tap X on the website", "fill in the form on the donation page") but has no URL, the agent exit sends it back once to find the real URL (it must be
# added at that stage; rewrites may not add links). Cue word lists are Chinese by design.
_ACT = r"(?:去|到|打开|登录|登入|进入|访问|填写|填|提交)"
LINK_CUE_RE = re.compile(r"官网|官方网站|" + _ACT + r"[^。!?!?\n,,;;]{0,12}?(?:网站|网页|页面|表单|门户|主页|网址)"
                         r"|在线(?:填|捐|报名|申请|支付|付款|预约)|点(?:击|一下)?\s*[「“\"'【\[]?\s*[A-Za-z]{2,}")
#: asking the user to reply with a word to confirm (confirmation is only via button cards): shared by the card summary gate (cardconfirm) and the mistake-book good-example check
APPROVAL_RE = re.compile(
    r"回(?:复|我|给我|个|一声|一句|一下|一字|一个字|一个|\s|[「『“\"‘]){0,12}"
    r"(?:做|再?发|确认)(?=$|[」』”\"’。\uff0c,.!?！？\s]|就|后|再|即可|吧)|"
    r"(?:点头|同意|说可以|说好|确认|觉得[ \t]*OK|说[ \t]*OK)(?:后|的话|了|一下)?[\s,，]*"
    r"(?:我|就|再){1,4}(?:帮你|替你|去)?(?:发|做|执行|写|改|建|加|提交|取消|删除)", re.I)
NO_LINK_RE = re.compile(r"(?:没|未)(?:有)?(?:查|找)到[^。!?!?\n]{0,8}(?:链接|地址|网址)|找不到[^。!?!?\n]{0,8}(?:链接|地址|网址)")


def link_missing(text: str) -> str:
    """-> the triggering words (a link is needed); "" when it explicitly says no link was found / no web page is mentioned /
    every line mentioning a page (or the line right before/after) has a URL. A URL elsewhere (school homepage, source
    link) must not excuse a form mentioned without one."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):          # "no link found" only covers its own spot, not others
        m = LINK_CUE_RE.search(URL_RE.sub(" ", ln))
        near = lines[max(0, i - 1):i + 2]
        if m and not any(urls(x) or NO_LINK_RE.search(x) for x in near):
            return m.group(0)
    return ""


def unseen_urls(reply: str, before: str, sources: list[str]) -> list[str]:
    """URLs added in the link-retry round that do not appear verbatim in anything read this round (question / context /
    tool results): most likely invented by the model."""
    def norm(u: str) -> str:
        return u.rstrip("/")
    have = {norm(u) for u in urls(before)} | {norm(u) for u in urls("\n".join(sources or ()))}
    return [u for u in urls(reply) if norm(u) not in have]      # compare whole URLs (not substrings: /forms/123 != /forms/1234)


def retry_drift(before: str, after: str, sources: list[str]) -> list[str]:
    """The link-retry round may only add links: list numbers with 2+ digits (amounts / dates / times) lost from the first
    version, or new numbers present neither in the first version nor in the sources."""
    def nums(x: str) -> set[str]:
        return {n.replace(",", "") for n in NUM_RE.findall(URL_RE.sub(" ", x or ""))}
    a, b, src = nums(before), nums(after), nums("\n".join(sources or ()))
    return sorted(a - b) + sorted(b - a - src)


# Link-retry instruction sent back to the agent (Chinese conversation).
LINK_RETRY = ("你的回答里提到了网站 / 页面 / 表单(「{cue}」),但没给可点的链接。把要 Alex 去的那个页面的完整地址写成 "
              "[文字](https://…)(用搜索 / 学校工具查到真实地址,⛔ 编造、⛔ 只给首页糊弄);确实查不到就明说「我没查到链接」。"
              "其余内容和格式不变。")
