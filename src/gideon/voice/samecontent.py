# -*- coding: utf-8 -*-
"""Are two texts to be spoken "the same thing" (bl-693476e4). Rewrite checking and recording reuse share this one criterion; when unsure, the answer is no.

No name / place / activity word lists (one missing word lets things through): normalize both sides the same way (one reading for numbers and times, written words to spoken ones, drop announcer boilerplate and
sentence-final particles), then clauses must match one by one, every character in order. So any difference in time, number, name, place, activity, object or negation fails.
Questions and statements are kept apart; where the breaks fall is content too ("不，要带伞" ≠ "不要带伞", "球拍，卖完了" ≠ "球，拍卖完了").
"""
from __future__ import annotations

import re
import unicodedata

from . import textcheck

# Chinese by design: the word lists below normalize Chinese speech text.
NEGATION = "不没别未勿无莫非甭"
#: Written words → spoken ones (applied to both sides). ⛔ Negation meaning and numbers must not change across the replacement
SYNONYMS = (("请勿", "别"), ("切勿", "别"), (r"不要(?![紧的脸])", "别"), ("甭", "别"), ("无需", "不用"), ("尚未", "还没"),
            ("携带", "带"), ("雨伞", "伞"), ("用餐", "吃饭"), ("就餐", "吃饭"), ("就寝", "睡觉"), ("前往", "去"),
            ("抵达", "到"), ("返回", "回"), ("观看", "看"), ("出发", "出门"), ("目前", "现在"), ("立即", "马上"),
            ("立刻", "马上"), ("您", "你"), ("咱们", "我们"))
#: Boilerplate whose presence does not change the meaning. Leading ones are removed only at the start of a clause ("我提醒你…" mid-sentence is content); ⛔ whole words only (a single character would eat "请假")
LEADING = ("温馨提示", "请注意一下", "请注意", "注意一下", "提醒一下", "提醒你", "记得", r"请(?![假客问教帖])")
#: Removable mid-sentence too; not removed after a negation. "记得" only counts after "要 / 该" ("爸爸记得带" ≠ "爸爸带")
INSIDE = (r"一下(?!子)", r"(?<=[要该])记得", r"把(?=伞)")
PARTICLES = "啊呀啦咯啰喽嘞哇哟呦呐哦噢喔嘛哎诶唉欸嗯哈呢吗"
_END = re.compile(rf"(?:[{PARTICLES}]|(?<![酒网清书氧贴])吧|(?<![不得])了)+$")
_LEAD = re.compile(rf"^(?:{'|'.join(LEADING)})+")
#: Only these marks are not content; ≥ ≤ % + - = / $ and the like are all content
_DECOR = re.compile(r"""[\s"'`“”‘’「」『』《》()\[\]【】·—]+""")
_BREAKS = r"，。！？…~～、；：,!?;:.\s"
_CLAUSE = re.compile(rf"([^{_BREAKS}]+)([{_BREAKS}]*)")


def _numbers(s: str) -> str:
    """Unify numbers and clock times to the Chinese reading; "两" counts as "二"; a tilde between numbers is "到"."""
    s = re.sub(r"(?<=\d)\s*[~～]\s*(?=\d)", "到", s)
    s = re.sub(r"(?<![0-9a-z])[-−﹣－](?=\d)", "负", s)
    s = re.sub(r"(\d{4})(?=年)", lambda m: "".join(textcheck.DIGITS[int(c)] for c in m.group(1)), s)
    s = re.sub(r"(\d{1,2}):00", r"\1点", s)
    s = re.sub(r"(\d{1,2}):0(\d)", r"\1点零\2", s)
    s = re.sub(r"(\d{1,2}):(\d{2})", r"\1点\2", s)
    s = re.sub(r"(\d+(?:\.\d+)?)%", r"百分之\1", s)
    s = re.sub(r"\d+(?:\.\d+)?", lambda m: textcheck._num(m.group(0)), s)
    return s.replace("〇", "零").replace("两", "二").replace("点半", "点三十").replace("点钟", "点").replace("点整", "点")


def _split(text: str) -> list[tuple[str, str]]:
    """→ [(clause, following punctuation)]; native markup removed, numbers unified first (decimal points and clock colons are not clause breaks)."""
    s = unicodedata.normalize("NFKC", re.sub(r"\[[^\[\]]*\]", "", text)).lower()
    return _CLAUSE.findall(_numbers(s))


def _clause(c: str) -> str:
    c = _END.sub("", _DECOR.sub("", c))
    for hard, soft in SYNONYMS:
        c = re.sub(hard, soft, c)
    c = _LEAD.sub("", c)
    for f in INSIDE:
        c = re.sub(rf"(?<![{NEGATION}用])(?:{f})", "", c)
    return _END.sub("", c)


def clauses(text: str) -> list[str]:
    """Clauses after normalization (empty ones dropped); a question (with a question mark, or ending in 吗 / 么 / 呢) gets `?` appended, position compared too."""
    out = []
    for c, tail in _split(text):
        ask = "?" if "?" in tail or c.endswith(("吗", "么", "呢")) else ""
        if x := _clause(c) + ask:
            out.append(x)
    return out


def difference(a: str, b: str) -> str:
    """→ empty string = same thing; otherwise one sentence saying what differs (shown to the model when re-asking for a rewrite)."""
    ca, cb = clauses(a), clauses(b)
    if not ca or not cb:
        return "one side has no content"
    if ca == cb:
        return ""
    if [c.rstrip("?") for c in ca] == [c.rstrip("?") for c in cb]:
        return "question vs statement changed"
    return f"content changed: the original is \"{'／'.join(ca)}\", now it is \"{'／'.join(cb)}\""


def same(a: str, b: str) -> bool:
    return not difference(a, b)
