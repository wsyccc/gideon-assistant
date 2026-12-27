# -*- coding: utf-8 -*-
"""Links in Klasso pushes are copied verbatim from the source by code (graph node `links`, spec: docs/design/klasso-watch-flow.md).

The teacher wrote `**https://youtu.be/...**` and the push carried the model summary's copy with one character wrong (V copied as W, would not open).
Root cause: links came only through the model summary. Fix (all pure functions, ⛔ no model):
- `source_links`: take addresses from the teacher's text / comments / PDF text: first undo turndown's backslash escapes (`\\_` → `_`), then strip wrappers
  (`**` / `_` / `~` / backtick), sentence punctuation and unpaired right parentheses, dedup in order; Klasso's own signed image URLs (they expire) don't count.
- `fix_text`: every address in model-written text is checked against the source: identical stays; same site and very close (one or two characters off) is replaced with the source's; the rest is removed (⛔ keep no wrong link).
- `lines`: list "链接:<address>" at the end of the body, one per line (the Feishu card groups them under the "链接" label).
"""
# Chinese by design: the labels and notes pushed to the family.
from __future__ import annotations

import re
from urllib.parse import urlsplit

URL_RE = re.compile(r"https?://[^\s<>\"'\[\]{}\u2000-\u206f\u3000-\u9fff\uff00-\uffef]+")   # excludes U+2000-206F on top of plainout.URL_RE:
# curly quotes / … / — / zero-width space (Klasso bodies often have \u200b after a link) are not part of an address
MD_ESC = re.compile(r"\\([!-/:-@\[-`{-~])")     # turndown escapes: \_ \* \[ … -> the literal character
WRAP = "*`"                                      # bold / code wrappers: always stripped from the end of an address (real addresses don't end with them)
WRAP_IF_OPENED = "_~"                            # italic / strikethrough: stripped only if opened earlier on the line (real addresses can end with _ / ~: Drive ids, /~user)
TAIL = ".,;:!?(\"'"
SKIP_HOSTS = ("imaging.klasso.example", "assets.klasso.example")   # signed image URLs / attachment originals expire; images and PDFs go as attachments
NEAR_EDITS = 2              # same site as a source address, length diff <= 1, edit distance <= this = a miscopy of it (V->W is 1); farther ones are only removed, not replaced
MAX_LINKS = 10              # list at most this many at the end (see Klasso for the rest)
HEAD = "链接:"
GONE = "(见文末链接)"             # note left where a model-written address was removed (when the source has links)


def _clean(raw: str, wrap: str = "") -> str:
    """Strip trailing punctuation, unpaired right parentheses and wrappers in wrap (those right before the address; real addresses ending in _ / ~ are kept)."""
    u = raw
    if ")(" in u:                                # [text](address)(note): the address ends at ")"
        u = u[:u.index(")(") + 1]
    while True:
        v = u.rstrip(TAIL + wrap)
        while v.endswith(")") and v.count("(") < v.count(")"):
            v = v[:-1]
        if v == u:
            return u
        u = v


def _host(u: str) -> str:
    try:
        return (urlsplit(u).hostname or "").lower()
    except ValueError:
        return ""


def _opened(before: str, c: str) -> bool:
    """Is there an unclosed c wrapper before the address on this line ("_see https://…_", "~~text https://…~~"): the number of c runs is odd and the last one starts a word;
    "Form_A:", "snake_case", a _ inside an earlier address and a closed "_x_" don't count."""
    runs = list(re.finditer(re.escape(c) + "+", before))
    if len(runs) % 2 == 0:
        return False
    i = runs[-1].start()
    return i == 0 or not before[i - 1].isalnum()


def spans(text: str) -> list[tuple[int, int, str]]:
    """Addresses in the text -> [(start, end, address)]; end = after stripping wrappers / sentence punctuation (the wrappers stay in the source)."""
    out, t = [], text or ""
    for m in URL_RE.finditer(t):
        before = t[t.rfind("\n", 0, m.start()) + 1:m.start()]          # text before the address on the line (the ** of "**视频:https://…**" sits before the label)
        u = _clean(m.group(0), WRAP + "".join(c for c in WRAP_IF_OPENED if _opened(before, c)))
        if _host(u):
            out.append((m.start(), m.start() + len(u), u))
    return out


def source_links(texts) -> list[str]:
    """Addresses in the source (teacher message markdown / comments / PDF text), deduped in order; Klasso signed image URLs excluded."""
    out: list[str] = []
    for t in texts:
        for _, _, u in spans(MD_ESC.sub(r"\1", str(t or ""))):
            if _host(u) not in SKIP_HOSTS and u not in out:
                out.append(u)
    return out


def _edits(a: str, b: str) -> int:
    """Edit distance (Levenshtein; addresses are tens to hundreds of characters, fast enough)."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def nearest(u: str, src: list[str]) -> str:
    """Which source address did the model's u miscopy by a character or two (same site, length diff <= 1, edit distance <= NEAR_EDITS, closest); none -> "".
    ⛔ Don't loosen to "similar enough": two same-site addresses differing by an id are different places; a wrong swap is worse than removal (the link line still has the original)."""
    h = _host(u)
    best, score = "", NEAR_EDITS + 1
    for s in src:
        if _host(s) != h or abs(len(s) - len(u)) > 1:
            continue
        d = _edits(u, s)
        if d < score:
            best, score = s, d
    return best


def private(src: list[str]) -> list[str]:
    """Carries a personal credential (token / signature / email params, payment page + long random string; `actionlinks.is_private`, as gmail):
    Klasso pushes go to the family group, ⛔ not there."""
    from gideon.actionlinks import is_private
    return [u for u in src if is_private(u)]


def fix_text(text: str, src: list[str], hide=(), also=()) -> tuple[str, list[tuple[str, str]]]:
    """Model-written text: an address not in the source is replaced by the closest source one, removed if close to none; ones in / like hide (personal links) are removed too.
    also = addresses read from an image transcript (a second look): a summary address identical to it = two independent reads agree, keep; ⛔ never swap to it (also model-read).
    Removal: `[text](address)` becomes "text"; a bare address becomes GONE (when the source has links, so "视频链接:" isn't left empty), or is dropped if there are none.
    Positions are recomputed after every change (removing "[" shifts later offsets); turndown escapes copied by the model are undone before comparing.
    -> (new text, [(wrong, replacement / "")])."""
    t, bad = str(text or ""), []
    for _ in range(4 * len(spans(t)) + 1):             # one change per round: a swapped one is recognised next round; a removed one is no longer an address
        for a, b, u in spans(t):
            v = MD_ESC.sub(r"\1", u)
            right = v if (v in src or v in also) else nearest(v, src)
            right = "" if right in hide else right
            if not (right and len(right) >= len(u) and t[a:a + len(right)] == right):   # already the source one (including a tail stripped as a wrapper)
                break
        else:
            return t, bad
        bad.append((u, right))
        k = t.rfind("[", 0, a)
        if not right and k >= 0 and t[a - 2:a] == "](" and t[b:b + 1] == ")" and "\n" not in t[k:a]:
            t = t[:k] + t[k + 1:a - 2] + t[b + 1:]     # [text](address) -> text (an address inside text is checked next round)
        else:
            t = t[:a] + (right or (GONE if src else "")) + t[b:]
    for a, b, u in reversed(spans(t)):                # rounds exhausted (shouldn't happen): remove everything unchecked, ⛔ no half-checked send
        if MD_ESC.sub(r"\1", u) not in src and u not in also or u in hide:
            bad.append((u, ""))
            t = t[:a] + t[b:]
    return t, bad


def fix_summary(summary, src: list[str], hide=(), also=()):
    """Same for every text in the model summary dict (todo / image notes too); the conversation calendar re-render (`_rerender`) uses it, ⛔ so wrong links aren't rendered back."""
    if isinstance(summary, str):
        return fix_text(summary, src, hide, also)[0]
    if isinstance(summary, dict):
        return {k: fix_summary(v, src, hide, also) for k, v in summary.items()}
    if isinstance(summary, (list, tuple)):
        return type(summary)(fix_summary(v, src, hide, also) for v in summary)
    return summary


def lines(src: list[str], hidden: int = 0) -> str:
    """Link lines at the end of the body: "链接:<address>" per line; more than MAX_LINKS / personal links kept out of the group -> say to look in Klasso."""
    out = [HEAD + u for u in src[:MAX_LINKS]]
    if len(src) > MAX_LINKS:
        out.append(f"(另有 {len(src) - MAX_LINKS} 条链接没列,去 Klasso 看)")
    if hidden:
        out.append(f"(另有 {hidden} 个带个人凭据的链接没放进群消息,去 Klasso 看)")
    return "\n".join(out)
