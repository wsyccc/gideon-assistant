# -*- coding: utf-8 -*-
"""Typed decision words, and the test for "asks them to type a word back" phrasings (guide docs/design/ask-buttons.md).

Anything Alex must decide gets a button card, never a request to type "修 / 做 / 加 / 可以 / 撤"; typing still works but is not advertised.
Three users share this module, never keep separate word lists:
- typed compatibility: `is_yes` / `is_no` (accepted at once when the topic has an object awaiting confirmation);
- exit gate: `strip_asks` (promises like 回「X」我就… in model-written text are removed; the caller puts up a button card instead);
- code gate: `template_asks` (tests/test_ask_by_button.py scans in-repo message templates; new hits fail).

Pure functions, no DB, no network.
"""
from __future__ import annotations

import re

# Chinese by design: words and patterns parsed from family messages / matched in reply text, and the reply phrases that replace them.
_YES_STEM = ("修", "做", "加", "执行", "开干", "开始做", "确认", "确认执行", "可以", "可以的", "好", "好的", "行")
_YES_TAIL = ("", "吧", "啊", "一下", "下", "它", "这个")      # never 「了」: 「做了 / 修了」 reports that they finished it
YES = frozenset(s + t for s in _YES_STEM for t in _YES_TAIL) | frozenset(
    a + b for a in ("好", "好的", "可以", "行") for b in ("做", "做吧", "修", "修吧", "加", "加吧", "执行")) | {"ok", "yes", "go", "y"}
NO = frozenset({"取消", "取消吧", "不做", "不做了", "撤", "撤了", "撤销", "撤掉", "算了", "算了吧", "不用", "不用了", "不要", "别做",
                "别做了", "先不做", "不修", "不修了", "不加", "不加了", "no", "n"})


def norm(text: str) -> str:
    return re.sub(r"[\s。!！.,，~～、]+", "", text or "").lower()


def is_yes(text: str) -> bool:
    """The whole message is a confirmation word (questions like 「做不做」「怎么修」 don't count)."""
    return norm(text) in YES


def is_no(text: str) -> bool:
    return norm(text) in NO


# ---------------------------------------------------------------- "asks them to type" phrasings

_WORD = (r"(?:修|做|加上这几张|加上|加|派吧|派|升|撤|发吧|发|好的|好|可以|行|确认执行|确认发送|确认|同意|执行|开干|取消|不做|算了|"
         r"就这样派吧|[0-9、]{1,9} ?去派吧|写排期|重开这单|改闸|恢复派活|恢复自动派|不卖了|没问题|[Oo][Kk]|[Yy][Ee][Ss])")
_OPEN, _CLOSE = r"[「『“\"‘']", r"[」』”\"’']"
_VERB = r"(?:回复|回个|回一个|回一句|回一声|回我|回|说一声|说个|说|打字|打|发送|发)"
#: 「回「做」」「说一声「重开这单」」「回复『可以』」: verb + quoted command word (other quoted text = quoting someone, not counted)
_QUOTED = re.compile(rf"{_VERB}\s*(?:我|一下)?\s*{_OPEN}\s*{_WORD}(?:\s*[Tt]?\d+)?[吧了]?\s*{_CLOSE}")
#: unquoted 「回个修我就…」「回 做,我就建单」
_BARE = re.compile(r"回(?:复|个|我|一句|一声)?\s*(?:修|做|加|派|升)[吧]?\s*[,\uff0c]?\s*(?=我(?:就|才|再)|就(?:建|修|做|派|执行|动手))")
#: the sentence is addressed to the reader (asking them to act), not reporting what someone else replied
_ADDRESSED = re.compile(r"我(?:就|才|再|会)|即可|就(?:可以|行|执行|建|发|做|派|动手|排)|才(?:动手|执行|发|做|建|算|会)|请|你|"
                        r"想[^。\n]{0,12}(?:回|说)|要(?:做|修|派|发|加|是)?[^。\n]{0,10}(?:回|说)|不做|直接(?:回|说)|"
                        r"^\s*(?:要你做什么[::]\s*)?(?:回|说|打|发)")
_SENTENCE = re.compile(r"[^。！？!?\n]*[。！？!?]?\n?|\n")
_CLAUSE = re.compile(r"[^,，;；]*[,，;；]?")
#: a small conditional clause before the promise (「想做进去的话,」「要是同意,」), removed together
_LEAD = re.compile(r"^(?:(?:如果|要是|若|想|要|需要|同意|没问题|对的话|可以的话)[^,，;；]{0,14}|[^,，;；]{0,12}的话)[,，;；]$")
_LABEL = re.compile(r"^(\s*(?:要你做什么|下一步)\s*[::]\s*)")
NOTHING_TYPED = "不用回话。"


#: 「你不用回「做」」: telling them not to type, not a promise
_NEGATED = re.compile(r"(?:不用|不必|无需|无须|不需要|用不着|别|不要)[^,，;；]{0,6}$")
#: quoting someone else (「老师说「好」」): not asking the reader to type
_REPORTED = re.compile(r"(?:老师|他|她|对方|客服|群里|妈妈|爸爸|奶奶|接口)[^,，。]{0,6}$")
#: the whole 「回「X」」: with buttons, replaced in place by which button to tap
_ASK_PHRASE = re.compile(rf"{_QUOTED.pattern}|回(?:复|个|我|一句|一声)?\s*(?:修|做|加|派|升)[吧]?(?=\s*[,\uff0c]?\s*(?:我(?:就|才|再)|就))")
_DECLINES = re.compile(r"取消|不做|算了|撤|不卖")


#: sending / replying to a third party is an operating step (「在运维群发『确认』给值班员」), not asking the reader to reply to the bot
_TO_OTHERS_BEFORE = re.compile(r"(?:(?:在|去|到)[^,，。;；]{0,8}群[^,，。;；]{0,3}|(?:给|向|跟|(?<![核校比查针绝])对(?![后的了吗不]))(?!我)[^,，。;；]{1,8})$")
_TO_OTHERS_AFTER = re.compile(r"\s*(?:给|到)(?!我)")


def _not_ours(sentence: str, start: int, end: int) -> bool:
    """This 「回「X」」 is not asking the reader to type: negated (不用回), quoting others (老师说), or an operating step sent to a third party."""
    head = sentence[:start]
    return bool(_NEGATED.search(head) or _REPORTED.search(head) or _TO_OTHERS_BEFORE.search(head)
                or _TO_OTHERS_AFTER.match(sentence, end))


def to_buttons(text: str) -> str:
    """Swap the words asking them to type for tapping a button (opposite-meaning words point to 「取消」); steps, guard conditions and impact in the sentence stay verbatim: that is what they approve.
    Quoted / negated ones stay as is."""
    def swap(m: re.Match) -> str:
        if _not_ours(m.string, m.start(), m.end()):
            return m.group(0)
        return "点「取消」" if _DECLINES.search(m.group(0)) else "点「确认」"
    return _ASK_PHRASE.sub(swap, text or "")


#: words in a promise sentence that point to nothing specific (subject, condition, 「执行 / 这个方案 / 建排期」); what remains after removing them = the thing named
_FILLER = re.compile(r"要你做什么|下一步|如果|要是|同意|没问题|可以的话|的话|需要|开始|直接|按照|这个|这套|这条|这项|这版|上面|上述|下面|以上|"
                     r"方案|计划|处理|执行|动手|部署|落实|修复|建排期|建单|排期|入队|派活|gideon-?dev|一下|按钮|卡片|确认|即可|然后|这样|现在|"
                     r"马上|我|就|才|再|会|去|来|请|你|要|想|若|按|照|该|修|做|办|派|它|点|可以|行|好|吧|了|的|并|给|收到后")


def object_of(sentence: str) -> str:
    """The thing a promise sentence names (normalized); for a bare 「回「做」我就执行」 → empty string."""
    rest = _BARE.sub(" ", _QUOTED.sub(" ", sentence or ""))
    return re.sub(r"[\W_]+", "", _FILLER.sub("", rest.lower()))


def _asks(sentence: str) -> bool:
    return bool(_starts(sentence) and _ADDRESSED.search(sentence.strip()))


def _starts(text: str) -> list[int]:
    """Where each place that asks the reader to type starts (quoted / negated / third-party ones excluded)."""
    return [m.start() for rx in (_QUOTED, _BARE) for m in rx.finditer(text) if not _not_ours(text, m.start(), m.end())]


def strip_asks(text: str, *, replace: str = "", keep: tuple[str, ...] = (), buttons: bool = False) -> tuple[str, list[str]]:
    """Remove the "type a word back" part → (cleaned text, removed sentences); returned unchanged when there is no promise.
    Deletes from the clause with the promise to sentence end (earlier facts stay); an emptied 「要你做什么:」 line gets `replace` (default 「不用回话。」).
    keep = blocks that must not be touched (draft / original reply text awaiting sending).
    buttons = there is a button for this: don't delete sentences, only swap 「回「X」」 for which button to tap (`to_buttons`)."""
    if not text:
        return text, []
    held = {f"\x00{i}\x00": k for i, k in enumerate(keep) if k and k in text}
    body_text = text
    for mark, k in held.items():
        body_text = body_text.replace(k, mark)
    out, found = [], []
    for raw in _SENTENCE.findall(body_text):
        sentence = raw.rstrip("\n")
        newline = raw[len(sentence):]
        if not _asks(sentence):
            out.append(raw)
            continue
        found.append(sentence.strip())
        if buttons:
            out.append(to_buttons(sentence) + newline)
            continue
        label = _LABEL.match(sentence)
        body = sentence[label.end():] if label else sentence
        clauses = [c for c in _CLAUSE.findall(body) if c]
        first = min(_starts(body), default=0)          # delete from the first clause that really asks them to type (earlier quotes / facts stay)
        cut = next((i for i in range(len(clauses)) if len("".join(clauses[:i + 1])) > first), 0)
        if cut and _LEAD.match(clauses[cut - 1].strip()):
            cut -= 1
        lost = re.findall("\x00\\d+\x00", body[len("".join(clauses[:cut])):])      # draft text following the promise must not be deleted with it
        left = "".join(clauses[:cut]).rstrip(",，;； ")
        if left:
            left += "。"
        if lost:
            left += ("\n" if left else "") + "\n".join(lost)
        if label:
            left = label.group(1) + (left + replace if left else replace or NOTHING_TYPED)
        out.append(left + newline if left else "")
    if not found:
        return text, []
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
    for mark, k in held.items():
        cleaned = cleaned.replace(mark, k)
    return cleaned, found


def template_asks(literal: str) -> list[str]:
    """For the code gate: 「回「X」」-style text in in-repo message templates (string literals). Stricter than the exit gate: ignores whether it addresses the reader,
    the few third-party quotes are registered one by one in the gate. f-string placeholders arrive as `{}`; a placeholder inside quotes counts too."""
    text = literal or ""
    hits = [m.group(0) for m in _QUOTED.finditer(text)]
    hits += [m.group(0) for m in _BARE.finditer(text)]
    hits += [m.group(0) for m in re.finditer(rf"(?:回复|回个|回一句|回我|回|说一声)\s*{_OPEN}\s*\{{\}}", text)]
    return hits
