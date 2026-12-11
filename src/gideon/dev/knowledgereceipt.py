# -*- coding: utf-8 -*-
"""Knowledge receipt: an expert task must close by capturing knowledge — write / update one of that expert's
knowledge cards, or explicitly declare "no new knowledge".

The rule lives only here; dispatch verification (`Dispatcher.verify`) and ask result parsing (`ask.ask`) both call
it; ⛔ not enforced by prompt wording alone. Receipt syntax (a segment of the evidence / expert answer, up to ; or a
newline). The `知识:` / `无新知识` markers are a cross-module protocol parsed by code and kept verbatim:
- `知识:knowledge/<expert>/<slug>.md` (or just `<slug>`) — the card must really exist under `knowledge/<expert>/`;
- `知识: 无新知识 — <reason>` ("no new knowledge"; reason ≥6 non-space chars).
"""
from __future__ import annotations

import re
from pathlib import Path

RECEIPT_RE = re.compile(r"知识\s*[:：]([^;；\n]*)")
NONE_RE = re.compile(r"^无新知识[\s—–\-:：,，、(（]*(.*)$")
MIN_REASON = 6
TOKEN_RE = re.compile(r"[\w.\-/]+")


def hint(expert: str) -> str:
    return (f"`知识:knowledge/{expert}/<slug>.md` (wrote / updated a card) or "
            f"`知识: 无新知识 — <reason, ≥{MIN_REASON} chars>`")


def _chars(s: str) -> int:
    return len(re.sub(r"\s+", "", s))


def receipt_problem(text: str, expert: str, root: Path) -> str:
    """A valid knowledge receipt in text → ""; otherwise say what is missing."""
    segs = [m.group(1).strip() for m in RECEIPT_RE.finditer(text or "")]
    if not segs:
        return f"missing knowledge receipt; write {hint(expert)}"
    why = ""
    for seg in segs:
        none = NONE_RE.match(seg)
        if none:
            if _chars(none.group(1)) >= MIN_REASON:
                return ""
            why = f"`知识: 无新知识` needs a reason (≥{MIN_REASON} chars)"
            continue
        for tok in TOKEN_RE.findall(seg):
            stem = Path(tok).name.removesuffix(".md")
            if stem and (Path(root) / "knowledge" / expert / f"{stem}.md").is_file():
                return ""
        why = why or f"knowledge receipt {seg[:60]!r} does not point to an existing card under knowledge/{expert}/"
    return why


def task_suffix(expert: str) -> str:
    """Closing requirement auto-appended to expert task templates (so the dispatcher needn't write it each time)."""
    return (f"\n\n## Knowledge discipline (auto-appended)\nBefore starting, run "
            f"`bin/gideon-dev knowledge recall <keywords> --expert {expert}` to check existing knowledge; "
            f"when done, capture newly verified facts / pitfalls as a card under knowledge/{expert}/ (or update an "
            f"existing one). End with the receipt on its own line: {hint(expert)}. No receipt = not done.\n")
