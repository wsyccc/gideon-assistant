# -*- coding: utf-8 -*-
"""Text check (pure functions, standard library): the spoken audio (Whisper transcript) is compared with the source text by pronunciation (with tones).

Homophones pass (recognition often writes another character); sentence-final particles (啦 / 了 / 哦…) at clause ends are not compared, extra or swapped particles from recognition pass; numbers (incl. minus) are normalised to Chinese readings,
numbers and negation words must match exactly; an English name recognised as a similar-sounding Chinese transliteration goes into `unsure`, not an error. Otherwise one extra, missing or wrong-sounding character fails.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

PARTICLES = "啊呀啦了咯啰喽嘞哇哟呦呐哦噢喔呢吧呗嘛吗哎诶唉欸嗯儿"
NEGATION = "不没别未勿"
DIGITS = "零一二三四五六七八九"
NUMBER_CHARS = set(DIGITS + "十百千万半负")
#: a run of particles at a clause end (followed by punctuation / space / end); the "儿" in words like 女儿 / 男儿 does not count
#: the "了" in 受不了 / 不得了 / 吃得了 is a content word and does not count either
_TAIL = re.compile(rf"(?:(?![儿了])[{PARTICLES}]|(?<![不得])了|(?<![女男幼婴孤少宠胎健])儿)+(?=[^0-9a-z\u3400-\u9fff]|$)")
NAME_LIKE = 0.4                  # an English name and the recognised pinyin must be at least this similar to count as transliteration


def read_int(n: int) -> str:
    if n < 10:
        return DIGITS[n]
    out, zero, tail = "", False, n
    for unit, name in ((10000, "万"), (1000, "千"), (100, "百"), (10, "十"), (1, "")):
        q, tail = divmod(tail, unit)
        if q:
            head = read_int(q) if q >= 10 else DIGITS[q]
            out += ("零" if zero else "") + head + name
            zero = False
        elif out and tail:
            zero = True
    return out[1:] if out.startswith("一十") else out


def _num(s: str) -> str:
    whole, _, frac = s.partition(".")
    if len(whole) > 8 or (len(whole) > 1 and whole[0] == "0"):
        return "".join(DIGITS[int(c)] for c in whole) + ("点" + "".join(DIGITS[int(c)] for c in frac) if frac else "")
    return read_int(int(whole)) + ("点" + "".join(DIGITS[int(c)] for c in frac) if frac else "")


def norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", re.sub(r"\[[^\[\]]*\]", "", text)).lower()      # ％ ： and full-width digits fold to half-width first
    s = re.sub(r"(?<![0-9a-z])[-−﹣－](?=\d)", "负", s)
    s = re.sub(r"(\d)[,，](?=\d{3})", r"\1", s)
    s = re.sub(r"(\d{4})(?=年)", lambda m: "".join(DIGITS[int(c)] for c in m.group(1)), s)
    s = re.sub(r"(\d{1,2})[:：]00", r"\1点", s)
    s = re.sub(r"(\d{1,2})[:：]0(\d)", r"\1点零\2", s)
    s = re.sub(r"(\d{1,2})[:：](\d{2})", r"\1点\2", s)
    s = re.sub(r"(\d+(?:\.\d+)?)%", r"百分之\1", s)
    s = re.sub(r"(点)0(\d)(?!\d)", r"\1零\2", s)
    s = re.sub(r"\d+(?:\.\d+)?", lambda m: _num(m.group(0)), s)
    s = s.replace("〇", "零").replace("两", "二")
    s = re.sub(rf"点([{DIGITS}十]+)分(?!钟)", r"点\1", s)
    s = s.replace("点半", "点三十").replace("点钟", "点").replace("点整", "点")
    s = _TAIL.sub("", s)
    return " ".join(re.sub(r"[^0-9a-z\u3400-\u9fff]+", " ", s).split())


def pinyin(s: str, lazy_pinyin, style) -> list[str]:
    """Per-character pinyin with tones (neutral tone = 5), an English word counts as one. pypinyin is installed only in the engine venv, so the function is passed in."""
    return [p for t in lazy_pinyin(s, style=style, neutral_tone_with_five=True, errors=lambda c: c.split()) for p in t.split()]


def judge(want: str, heard: str, want_py: list[str], heard_py: list[str]) -> dict:
    """want / heard are already `norm`ed; *_py is per-character pinyin (an English word counts as one)."""
    diffs, unsure = [], []
    for kind, chars in (("numbers", NUMBER_CHARS), ("negations", set(NEGATION))):
        a, b = ([c for c in s if c in chars] for s in (want, heard))
        if a != b:
            diffs.append(f"{kind}: {''.join(a) or 'none'}→{''.join(b) or 'none'}")
    if not heard_py:
        diffs.append("nothing recognised")
    names = set(re.findall(r"[a-z]+", want))
    wc, hc = (re.findall(r"[0-9a-z]+|[\u3400-\u9fff]", s) for s in (want, heard))
    aligned = len(wc) == len(want_py) and len(hc) == len(heard_py)      # one character / word per pinyin; if not aligned, excuse no particle
    for op, i, j, k, m in SequenceMatcher(None, want_py, heard_py, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        a, b = want_py[i:j], heard_py[k:m]
        # recognition wrote an extra particle mid-clause, or swapped two particles: pass. In the source but missing from recognition fails (may be a content word, e.g. 了解)
        if aligned and op != "delete" and all(c in PARTICLES for c in wc[i:j] + hc[k:m]):
            continue
        # only Chinese transliteration is accepted: another English word recognised (on → off) is a misread; tone digits are dropped when comparing similarity
        # two-letter words (on / no) are too short and easily "similar" to other syllables: not excused
        if aligned and op == "replace" and all(x in names and len(x) >= 3 for x in a) and len(b) <= 5 * len(a) \
                and all(re.fullmatch(r"[\u3400-\u9fff]", c) for c in hc[k:m]) \
                and SequenceMatcher(None, "".join(a), re.sub(r"\d", "", "".join(b)), autojunk=False).ratio() >= NAME_LIKE:
            unsure.append(f"{' '.join(a)}→{' '.join(b)}")
        else:
            diffs.append(f"{' '.join(a) or '(none)'}→{' '.join(b) or '(none)'}")
    return {"ok": not diffs, "diffs": diffs, "unsure": unsure}
