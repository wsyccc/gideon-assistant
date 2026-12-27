# -*- coding: utf-8 -*-
"""Review whether an answer just restates the previous one. Pure code, no model.

Character similarity misses rewording (real pairs peak at 0.4), so look at two things: how many words (English words + Chinese bigrams) already appear in
what the bot has said; and whether new hard facts (emails, links, numbers) appear. No new facts and mostly old words = substantially the same; email drafts compare draft to draft.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

SAME = 0.6           # whole answer: this share of words already in the original answer = substantially the same
DRAFT_SAME = 0.5     # email draft: a reworded English letter still shares about half its content words
SAME_RUN = 0.5       # whole answer also needs this share of characters in verbatim runs: same words with subject/object swapped is not a restatement
RUN = 4              # this many consecutive characters counts as verbatim

_WORD = re.compile(r"[a-z][a-z']+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_FACT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|https?://[^\s)\]」]+|\d(?:[\d,]*\d)?(?:\.\d+)?")
_GREET = re.compile(r"\b(?:Hi|Hello|Dear)\b[^,，\n]{0,40}[,，]")
_SIGN = re.compile(r"\b(?:Thank you|Thanks|Best regards|Kind regards|Best|Regards|Sincerely)\b[,!.]?(?:\s*\n?\s*Alex\b)?", re.I)


def tokens(text: str) -> set[str]:
    t = (text or "").lower()
    out = set(_WORD.findall(t))
    for run in _CJK.findall(t):
        out.update(run[i:i + 2] for i in range(len(run) - 1))
    return out


def facts(text: str) -> set[str]:
    return {m.group(0).replace(",", "").rstrip(".").lower() for m in _FACT.finditer(text or "")}


def draft(text: str) -> str:
    """The English email draft in the text (salutation → sign-off); none → ""."""
    m = _GREET.search(text or "")
    if not m:
        return ""
    ends = [s.end() for s in _SIGN.finditer(text, m.end())]
    return text[m.start():ends[-1]] if ends else text[m.start():]


def _covered(part: str, whole: str) -> float:
    a = tokens(part)
    return len(a & tokens(whole)) / len(a) if a else 0.0


def _copied(part: str, whole: str) -> float:
    a, b = ("".join(re.findall(r"\w", x.lower())) for x in (part, whole))
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    return sum(m.size for m in blocks if m.size >= RUN) / len(a) if a else 0.0


def restates(answer: str, originals: list[str], known: str = "") -> str:
    """→ why it counts as a restatement (empty = something new). originals = what the bot already told Alex (card bodies included); known = what Alex said."""
    old = [o for o in originals if o]
    if not (answer or "").strip() or not old:
        return ""
    seen = facts("\n".join([*old, known]))
    mine, theirs = draft(answer), [d for d in map(draft, old) if d]
    if mine and theirs:
        cover = max(_covered(mine, d) for d in theirs)
        new_address = any("@" in f or f.startswith("http") for f in facts(answer) - seen)    # new recipient = a different letter
        if cover >= DRAFT_SAME and not facts(mine) - seen and not new_address:
            return f"rewrote the original draft (content words overlap {cover:.0%}, no new information)"
        return ""
    cover = _covered(answer, "\n".join(old))
    if cover >= SAME and not facts(answer) - seen and max(_copied(answer, o) for o in old) >= SAME_RUN:
        return f"substantially the same as the original answer (overlap {cover:.0%}, no new information)"
    return ""
