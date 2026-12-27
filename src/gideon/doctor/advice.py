# -*- coding: utf-8 -*-
"""Doctor replies to people must ⛔ not tell them to redo / resend elsewhere: code cannot verify that path works, and it may fail the same way.

Only "telling them to do it" phrasing counts; negations and statements such as "no need to resend" or "the bot resent it" do not.
"""
from __future__ import annotations

import re

# Chinese by design: patterns matched against the (Chinese) replies sent to the family.
_BOT = r"[「『\"]?\s*(?:Elsa|(?:Gideon\s*)?系统机器人|Gideon\s*系统)\s*[」』\"]?"
REDO_RE = re.compile(
    r"(?:重新发|重发|再发(?:一?[遍次条下])|再传(?:一?[遍次下])|重新(?:传|上传|提交|下单|说一[遍次]|问一[遍次])|重试|"
    r"再试(?:一?[下次]|试))(?!送?[了过])"
    r"|(?:请|麻烦|帮忙)[^\u3002!\uff01,\uff0c;\uff1b\n]{0,6}?再(?:发|传)(?!送?[了过])"
    r"|再(?:发|传)(?:给|到)(?:我|这[边里儿])(?!了|过)"
    r"|把[^\u3002!\uff01;\uff1b\n]{0,20}?再(?:发|传)(?!了|过|现|给你)"
    rf"|(?:发|转)(?:到|给|去)(?!了)\s*{_BOT}"                                     # send it as is to the Elsa chat
    rf"|(?:去|到|改到|换到|改在|在)\s*{_BOT}(?:那边|私聊|单聊|里|上)?(?:重新|再|直接)?(?:发|说|问|试|传)(?!了|出|现)",
    re.I)
# full-width punctuation is escaped: a negation only covers its own clause, ⛔ not the instruction after a comma
_NEGATED = re.compile(r"(?:别|不要|不用|无需|不必|不需要|不能|没法|⛔|自动|不会)[^,\uff0c\u3002;\uff1b!\uff01?\uff1f\n]{0,6}$")
_SENTENCE = re.compile(r"[^\u3002!\uff01?\uff1f;\uff1b\n]*[\u3002!\uff01?\uff1f;\uff1b]*")


def unverified_redo(text: str) -> str:
    """→ the matched span (telling them to redo / resend elsewhere); none → ""."""
    t = str(text or "")
    return next((m.group(0) for m in REDO_RE.finditer(t) if not _NEGATED.search(t[:m.start()])), "")


def drop_redo(text: str) -> str:
    """Drop whole sentences that tell them to redo (⛔ no bouncing back for the model to rephrase), keep the rest; only empty headings left → ""."""
    rows = []
    for line in str(text or "").split("\n"):
        kept = "".join(s for s in _SENTENCE.findall(line) if not unverified_redo(s))
        if kept.strip() or not line.strip():
            rows.append(kept)
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(rows)).strip()
    return "" if re.fullmatch(r"(?:##[^\n]*\s*)*", out) else out
