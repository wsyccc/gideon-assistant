"""Don't resend the same card in one thread + follow-up hint.

Failure: the owner asked three follow-ups in one thread and Elsa answered each with the same method card verbatim / an unrelated offer list.
- `repeats`: the reply to send is basically identical to one Gideon already sent in this thread (whole text equal, or body of 3+ lines ≥85% equal line by line) = resend, blocked in code;
  not blocked if the owner explicitly asks to send it again, or repeats the same question (`same_question`).
- `followup_hint`: when Gideon already cited 〔M number〕/〔O number〕 in the thread, tell the model this is a follow-up: answer directly from the step already reached, don't paste the method card again.
"""
from __future__ import annotations

import re

from gideon.deals import gate as DG

#: the owner asks to see it again (「再发一遍」「原文再贴一下」): resending is the answer, don't block
AGAIN_RE = re.compile(r"再(?:发|贴|列|给我?)(?:一[遍次下])?|再说一[遍次]|重发|重新发|原文|再看一[遍次下]")
#: layout stripped for line comparison: leading heading #, quote >, list marks / numbering, inline bold / code marks and spaces (never inline "-": "-100" ≠ "100")
_HEAD_RE = re.compile(r"^\s*(?:[#>*•·]+|[-—]+(?=\s)|\d{1,2}[.、)](?=\s))\s*")
_INLINE_RE = re.compile(r"\*\*|__|`|\s+")
MIN_LINE = 2          # lines shorter than this after stripping don't count (short conclusions like 「能退。」→「不能退。」 must count)
MIN_LINES = 3         # line-by-line comparison needs at least this many body lines; shorter ones only match as a whole

# Chinese by design: nudge and replies below are part of the Chinese chat.
NUDGE = ("\n\n【系统提示】你上一版回复和这个话题里 Gideon 已经发过的一条基本一样(同一张方法卡 / 同一份清单原样重发)。"
         "这句是接着问的:看清他这句具体问什么,从他已经做到的那一步往下直接回答;⛔ 再贴方法卡 / 清单 / 概述。")


#: the first line may differ only if it is a heading (#) / lead-in (ends with a colon) and not a correction (「# 不能退」 changes the conclusion, 「# 截止 12 月 30 日」 changes a number: not a resend)
REF_RE = re.compile(r"〔[A-Za-z]+\d+〕")      # digits in numbers like 〔M92〕 don't count as "a changed number"
FIX_RE = re.compile(r"不|没|别|勿|更正|纠正|错|其实|改成|\d")


def _lines(text: str, raw: list | None = None) -> list[str]:
    out = []
    for ln in (text or "").splitlines():
        n = _INLINE_RE.sub("", _HEAD_RE.sub("", ln))
        if len(n) >= MIN_LINE:
            out.append(n)
            if raw is not None:
                raw.append(ln)
    return out


def _lead_in(raw: str, norm: str) -> bool:
    """A different heading / lead-in (「# 西南」「按库里的说法:」) = allowed to differ; other first lines (conclusions, negated headings) are compared."""
    s = raw.strip()
    return (s.startswith("#") or s.endswith((":", "\uff1a"))) and not FIX_RE.search(REF_RE.sub("", norm))


def repeats(text: str, prior, question: str = "") -> bool:
    """text is basically a verbatim resend of one in prior: whole text equal after stripping layout; or every line of a ≥`MIN_LINES`-line body except the first (different heading / lead-in)
    appears verbatim in it (a changed number / one corrected conclusion doesn't count; a differing first line passes only if heading / lead-in, not a correction). Question asks to resend -> False."""
    if AGAIN_RE.search(question or ""):
        return False
    raw: list[str] = []
    a = _lines(text, raw)
    if not a:
        return False
    whole = "".join(a)
    for p in prior or ():
        b = _lines(p)
        if not b:
            continue
        if whole == "".join(b):
            return True
        bs = set(b)
        if len(a) >= MIN_LINES and all(x in bs for x in a[1:]) and (a[0] in bs or _lead_in(raw[0], a[0])):
            return True
    return False


def same_question(question: str, earlier: list[str] | tuple[str, ...]) -> bool:
    """His message equals something he already said in the thread (ignoring spaces / punctuation): he asked again, so the same answer is the answer, don't block it as a resend."""
    def norm(t: str) -> str:
        return re.sub(r"[\W_]+", "", t or "")
    q = norm(question)
    return bool(q) and any(norm(u) == q for u in earlier or ())


def fallback_text(question: str) -> str:
    """The model still resent after one retry: say so truthfully in code, never send the same text again. Never quote his words (may carry credentials / tool-call marks; the exit gate already passed)."""
    return ("# 这句我没答上来\n上面那条我已经发过了,不再重复贴。你这句我这次没能给出比上面更具体的回答;"
            "把卡住的那一步说具体些(比如做到哪一步了、页面上显示什么),我接着答。")


def followup_hint(context: str) -> str:
    """Which 〔M/O numbers〕 Gideon's latest answer with citations in the thread cited -> follow-up hint; none = "" (not a deals follow-up, nothing added)."""
    refs = DG.gideon_cites(context or "")      # only what Gideon itself said counts (〔O12〕 raised by him is not "already explained")
    if not refs:
        return ""
    cites = "".join(f"〔{r}〕" for r in refs[:3])
    return (f"【追问提示】这个话题里 Gideon 已经讲过{cites}(方法卡 / offer 清单只在第一次给,⛔ 再贴一遍、⛔ 换个说法复述它的概述)。"
            "如果他这句是接着问的:先看话题里他说过已经做到哪一步(比如哪笔已经报销了、报了多少),从那一步往下,直接回答他这句问的具体问题"
            "(是不是、怎么操作、按什么顺序、钱怎么走);库里没写细的操作(比如在航司网站上怎么改签、退款退回哪里)按一般做法讲清楚步骤,"
            "这几行不带编号、说明是一般做法;引知识库的说法照旧带编号和日期。他问的是新东西就照常查库答。")

