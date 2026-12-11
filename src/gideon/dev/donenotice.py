# -*- coding: utf-8 -*-
"""Plain-language body of the dispatch "done" notice.

Failure this prevents: a notice was rewritten from the item's creation-time title even though later notes had narrowed the scope,
and "live-tested" hid that the call merely succeeded (log=unknown) with nobody hearing it. Root cause: the rewriter only got the title plus
evidence truncated to 300 chars (cutting off the live-test section). Now code assembles the material and code checks the rewrite:

- "Requirement" follows the notes added after creation: a scope-changing note (`SCOPE_RE`) wins over title details
  (only the topic before the title's colon is kept); otherwise the title is used.
- "What was done / live test" uses the full done evidence (not truncated before the live-test section).
- Weak read-back (`weak_readback`: live test only shows the call succeeded / read-back unknown, nobody saw or heard it) -> must say
  `WEAK_LINE`; overclaims like "live-tested / verified" are rejected.
- The leftover-ticket list must not contain the item itself.
A rewrite that fails (`check_for`) -> code template (`fallback`) that satisfies all of the above.

The notice body, its section words and the regexes below are Chinese by design: the owner reads it, the scanned notes are
Chinese natural language, and `plainout.gate` enforces a Chinese three-section format.
"""
from __future__ import annotations

import re
from typing import Callable

from .. import plainout as PO
from . import backlog as B

#: Scope-changing phrases in notes: a matching clause is the latest requirement and overrides the title
SCOPE_RE = re.compile(r"改口|改为|改成|只用|只做|只要|不用|一律不|别做|不做|不在本单范围|不按|不看|不走|用英文|用中文"
                      r"|以[^,，。;；]{0,8}为准")
#: Live test only proves "the call succeeded": read-back unknown / unreadable / only the call return
WEAK_RE = re.compile(r"调用成功|只确认调用|返回\s*200|=\s*unknown|(?<![A-Za-z])unknown(?![A-Za-z])|读不回|读回不了|只能认|只证明调用|没人(?:确认|听到|看到)")
#: Someone saw / heard it -> not a weak read-back
STRONG_RE = re.compile(r"亲耳|亲眼|(?:Alex|Sam|有人)[^。;；,，]{0,12}(?:听到了|看到了|确认听到|确认看到)")
WEAK_LINE = "调用成功,但没人确认听到 / 看到"
#: Exclusive scope phrases: once a newer note has one, older ones of the same kind are overridden
EXCL_RE = re.compile(r"只用|只做|只要|改为|改成|改口")
#: Phrases a rewrite must not use when the read-back is weak (overclaims)
OVERCLAIM_RE = re.compile(r"已实测|已经实测|实测通过|实测过了|实测成功|验证通过|已验证|已经验证|(?<!没人)(?<!没有人)(?<!未)确认(?:能)?听到|已经播出|播出来了")
CJK = re.compile(r"[一-鿿]+")


def _notes_before_done(it: B.Item) -> list[str]:
    """Notes before the last done (chronological); no done entry -> all notes."""
    log = list(it.log or [])
    last_done = max((i for i, e in enumerate(log) if str(e.get("text", "")).startswith("done")), default=len(log))
    return [str(e["text"])[5:].strip() for e in log[:last_done] if str(e.get("text", "")).startswith("note")]


def _tidy(s: str) -> str:
    """Strip technical identifiers, then tidy leftovers: k=v, empty parens, dangling "ha." prefixes, arrow/stop symbols."""
    s = re.sub(r"[A-Za-z_]+=[\w.]+", "", s or "")
    s = PO.scrub(s)
    s = re.sub(r"(?<![A-Za-z])[a-z]{1,3}\.(?=\s*[一-鿿])", "", s)      # the "ha." left after removing an identifier like ha.say_room
    s = re.sub(r"(?<=[(（,，、\s])\.(?=[\s,，、)）])", "", s)              # lone dot left after removing identifiers on both sides
    s = re.sub(r"[⛔⇒→]", "", s)
    for _ in range(3):
        s = re.sub(r"[(（][\s,，、;；/.]*[)）]", "", s)
        s = re.sub(r"[、,，]\s*(?=[(（、,，])", "", s)
        s = re.sub(r"([(（])[\s,，、]+", r"\1", s)
        s = re.sub(r"[\s,，、]+([)）])", r"\1", s)
    return re.sub(r"\s{2,}", " ", s).strip(" ,，、;；")


def scope(it: B.Item, limit: int = 110) -> str:
    """Scope-changing clauses from notes added after creation (before done), newest first, identifiers stripped; none -> ""."""
    out: list[str] = []
    seen_excl = False      # newest to oldest: once an exclusive phrase is taken, older ones (incl. earlier in the same note) are overridden
    for note in reversed(_notes_before_done(it)):
        for sent in reversed(re.split(r"[。;；!！?？\n]", note)):
            for cl in reversed(re.split(r"[,，](?![^(（]*[)）])", _tidy(sent))):
                cl = re.sub(r"^.{0,20}?(?:改口|决定)\s*[:：]", "", cl).strip(" ,，、")
                # a dangling clause left after an identifier was removed -> skip
                if len(cl) < 4 or not SCOPE_RE.search(cl) or cl in out or re.search(r"\s的", cl):
                    continue
                if EXCL_RE.search(cl):
                    if seen_excl:
                        continue
                    seen_excl = True
                out.append(cl)
    out.reverse()                          # read chronologically
    while len(out) > 1 and len(",".join(out)) > limit:
        out.pop(0)                         # too long: drop the oldest first, never truncate the newest
    s = ",".join(out)
    return s if len(s) <= limit else s[:limit].rstrip(",， ") + "…"


def live_na(evidence: str) -> bool:
    """Every live-test section is "n/a — reason" (genuinely untestable)."""
    segs = [m.group(1).strip() for m in B.LIVE_TEST_RE.finditer(evidence or "")]
    return bool(segs) and all(B.NA_RE.match(x) for x in segs if x)


def _strong(seg: str) -> bool:
    """Someone saw / heard it; a negation in the preceding 4 chars ("nobody heard ...") does not count."""
    return any(not re.search(r"[没未无不]", seg[max(0, m.start() - 4):m.start()]) for m in STRONG_RE.finditer(seg))


def live_seg(evidence: str) -> str:
    return ";".join(s for s in (m.group(1).strip() for m in B.LIVE_TEST_RE.finditer(evidence or "")) if s)


def weak_readback(evidence: str) -> bool:
    """True if a live-test section only proves the call succeeded (read-back unknown / unreadable) and nobody saw or heard it."""
    # judge per section: a confirmed section must not mask another that is only unknown
    segs = [m.group(1).strip() for m in B.LIVE_TEST_RE.finditer(evidence or "")]
    return any(WEAK_RE.search(x) and not _strong(x) for x in segs if x)


def _topic(title: str) -> str:
    """Topic before the title's colon (details after it may have been overridden by notes)."""
    return re.split(r"[:：]", title or "", maxsplit=1)[0].strip()


def _done_text(evidence: str) -> str:
    """"What was done": evidence minus live-test / knowledge sections (identifiers stripped, short)."""
    rest = B.LIVE_TEST_RE.sub("", evidence or "")
    rest = re.sub(r"知识\s*[:：][^;；\n]*", "", rest)
    return _tidy(rest)[:140]


def fact(o, it: B.Item | None) -> dict:
    ev = (it.evidence if it else "") or ""
    return {"id": o.item, "result": o.result, "title": it.title if it else "", "scope": scope(it) if it else "",
            "evidence": ev, "weak": o.result == "verified" and weak_readback(ev), "detail": o.detail}


def raw_text(facts: list[dict], other_line: Callable[[dict], str]) -> str:
    """Material fed to the rewriter (excludes title details overridden by notes); non-done items use `other_line`."""
    out = []
    for f in facts:
        if f["result"] != "verified":
            out.append(other_line(f))
            continue
        out.append(f"{f['id']}「{_topic(f['title']) if f['scope'] else f['title']}」做完了")
        if f["scope"]:
            out.append(f"    要求(建单后改过,以备注为准):{f['scope']}")
        if dt := _done_text(f["evidence"]):
            out.append(f"    做了什么:{dt}")
        others = [t for t in dict.fromkeys(PO.TICKET_RE.findall(f["evidence"])) if t != f["id"]]
        if others:
            out.append(f"    相关 / 遗留单号(不含本单):{'、'.join(others)}")
        live = _tidy(live_seg(f["evidence"]))[:160]
        if live_na(f["evidence"]):
            out.append(f"    实测:没法实测({live})")
        elif f["weak"]:
            out.append(f"    实测:{live};{WEAK_LINE},不算验收过")
        elif live:
            out.append(f"    实测:{live}")
    return "\n".join(out)


def _banned(facts: list[dict], raw: str) -> set[str]:
    """3-char CJK fragments from the title details that are absent from the material = overridden wording the rewrite must not use (only for items whose scope changed)."""
    bad: set[str] = set()
    for f in facts:
        parts = re.split(r"[:：]", f["title"], maxsplit=1)
        if not f["scope"] or len(parts) < 2:
            continue
        for run in CJK.findall(parts[1]):
            bad |= {run[i:i + 3] for i in range(len(run) - 2) if run[i:i + 3] not in raw}
    return bad


def check_for(facts: list[dict], raw: str) -> Callable[[str], str | None]:
    """Fact-check a rewrite: OK -> None; otherwise a plain reason fed to the next rewrite tier (Chinese, since the rewrite is Chinese)."""
    banned = _banned(facts, raw)
    weak = any(f["weak"] for f in facts)
    ids = [f["id"] for f in facts]

    def check(out: str) -> str | None:
        if hit := next((b for b in sorted(banned) if b in out), None):
            return f"用了建单标题里已被备注改掉的说法「{hit}」:要求以备注为准,只照原文的「要求」写"
        if weak and (m := OVERCLAIM_RE.search(out)):
            return f"写了「{m.group(0)}」:实测只证明调用成功,要写「{WEAK_LINE}」"
        if weak and not ("调用成功" in out and "没人确认" in out):
            return f"实测只证明调用成功,必须写「{WEAK_LINE}」"
        for seg in re.findall(r"遗留[^。\n;；]*", out):
            if own := next((i for i in ids if i in seg), None):
                return f"把本单 {own} 当成了遗留:遗留只列原文里别的单号"
        return None
    return check


def fallback(facts: list[dict], head: str, plain: dict[str, str]) -> str:
    """Code template satisfying all rules without a model. plain = result -> plain wording (dispatch.RESULT_PLAIN)."""
    what = []
    for f in facts[:5]:
        if f["result"] != "verified":
            d = _tidy(f["detail"])[:40]
            what.append(f"{f['id']} {plain.get(f['result'], f['result'])}" + (f":{d}" if d else ""))
            continue
        # no scope note: add what the evidence says was actually done (implementation may differ from the title)
        req = f["scope"] or _tidy(f["title"])[:50] + (f";做了:{d[:50]}" if (d := _done_text(f["evidence"])) else "")
        live = ("没法实测" if live_na(f["evidence"]) else WEAK_LINE if f["weak"] else
                "实测过了" if live_seg(f["evidence"]) else "")
        what.append(f"{f['id']} 做完了:{req}" + (f";实测:{live}" if live else ""))
    if len(facts) > 5:
        what.append(f"另有 {len(facts) - 5} 条,见派活记录")
    weak = any(f["weak"] for f in facts)
    concl = head + (";有一条只确认了调用成功,没人确认听到 / 看到" if weak else "")
    todo = ("方便时亲自听 / 看一次那个功能有没有真起作用,不对告诉我" if weak else
            "看一眼没做完的那几条" if any(f["result"] != "verified" for f in facts) else "不用你做")
    return "\n".join([f"结论:{concl[:80]}", "发生了什么:" + "\n".join(what), f"要你做什么:{todo}"])


def body(outcomes: list, get_item: Callable[[str], B.Item | None], other_line: Callable[[dict], str], head: str,
         plain: dict[str, str], rewrite=None) -> str:
    """Body of the dispatch summary notice: plain-language gate + this module's fact check; failed rewrites fall back to the code template."""
    facts = [fact(o, get_item(o.item)) for o in outcomes]
    raw = raw_text(facts, other_line)
    return PO.gate(raw, title=head, rewrite=rewrite, fallback=fallback(facts, head, plain), check=check_for(facts, raw))
