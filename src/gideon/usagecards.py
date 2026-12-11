# -*- coding: utf-8 -*-
"""Runtime capability usage cards: "how to use this capability", written for the Elsa / system bots
(Qwen -> Codex -> Claude).

Design decision: the bots must know every capability and exhaust them before answering "I don't know". They get an
index of all capabilities, and the code *forces* the card of any capability they are about to use into context;
cards are length-capped. (Previously the catalog carried only id + a 2-character short name and there was no
bot-facing manual at runtime.)

- Source of truth: `docs/usage/<expert>.md`, one section `## <capability id>` per capability, with exactly the 7 fields
  in `FIELDS` (fixed order, each a `- Field:` bullet, continuation lines indented). A section is <= `CARD_MAX` chars,
  `Summary` <= `ONELINE_MAX` chars; `Params` must name every registered parameter; `Related` lists
  `<expert>/<slug>` (comma separated) or `None`.
- Validation `problems(reg)`: enabled capability without a card / missing or out-of-order fields / too long / card in
  the wrong expert file / card for a non-existent capability -> listed. `tests/test_usage_cards.py` pins the real repo
  to zero problems (pre-push runs the full suite, so a missing card cannot be pushed); `bin/gideon-dev usage check`
  uses the same check.
- Runtime: `oneline` feeds the capability catalog (injected on every call); `block(ids)` = those cards + summaries of
  linked knowledge cards. Capabilities preselected by `agent.handle` are merged into the system prompt up front;
  for a capability not preselected, the code hands over the card before the first call (write capabilities are not
  executed, read capabilities get the card attached to the result). Escalation tiers (deepanswer / sysagent) carry the
  full cards of every capability they may run. Never rely on the prompt asking the model to go look them up.
- Knowledge summaries read only the local cache `knowledge/<expert>/<slug>.md` (refreshed by knowledge list / recall);
  if missing, only the slug + a search hint is given. Never hit the database on the model-call path.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .config import REPO_ROOT

DIR = Path("docs") / "usage"
FIELDS = ("Summary", "Purpose", "Asks", "Params", "Returns", "Pitfalls", "Related")
# Limits are character counts. They were calibrated for Chinese cards (1200 / 40). English needs ~1.5-2x the
# characters for the same content but only ~1 token per 3-4 chars, versus ~1 token per CJK char, so 1600 English chars
# is still fewer prompt tokens than 1200 CJK chars (injection budget: ~8 cards per prompt). 1600 also keeps
# deals/kb.py TOOL_WRAP_MARGIN (2000) >= CARD_MAX + 400. Do not raise further: split or trim cards instead.
CARD_MAX = 1600          # max chars per section (including the heading)
ONELINE_MAX = 60         # max chars of the catalog one-liner (the full catalog is sent every time)
MARK = "[Capability usage card]"
KNOW_REF_RE = re.compile(r"^(gideon(?:-[a-z]+)?)/([a-z0-9][a-z0-9-]{2,60})$")
_HEAD_RE = re.compile(r"^##\s+(\S+)\s*$")
_FIELD_RE = re.compile(r"^- ([^::\s]{1,8})[::]\s*(.*)$")
NONE_WORDS = ("None", "none", "None.", "(none)")


@dataclass(frozen=True)
class Card:
    id: str
    expert: str              # expert owning the file (docs/usage/<expert>.md)
    path: str
    fields: dict = field(default_factory=dict)
    text: str = ""           # full section text (including the ## heading)
    order: tuple[str, ...] = ()

    @property
    def knowledge(self) -> tuple[str, ...]:
        raw = (self.fields.get("Related") or "").strip()
        if not raw or raw in NONE_WORDS:
            return ()
        return tuple(x.strip() for x in re.split(r"[、,,;;\s]+", raw) if x.strip())


def parse_file(path: Path, expert: str) -> list[Card]:
    """One docs/usage/<expert>.md -> list of cards. Preamble before the first `## ` is ignored; inside a section only
    `- Field:` lines start a field, indented lines continue the previous one."""
    cards: list[Card] = []
    cur: dict | None = None

    def close():
        if cur is not None:
            cards.append(Card(cur["id"], expert, str(path), dict(cur["fields"]), "\n".join(cur["lines"]).strip(),
                              tuple(cur["order"])))

    for line in path.read_text(encoding="utf-8").splitlines():
        m = _HEAD_RE.match(line)
        if m:
            close()
            cur = {"id": m.group(1), "fields": {}, "order": [], "lines": [line], "last": None}
            continue
        if cur is None:
            continue
        cur["lines"].append(line)
        f = _FIELD_RE.match(line)
        if f:
            name = f.group(1).strip()
            cur["order"].append(name)
            cur["fields"][name] = f.group(2).strip()
            cur["last"] = name
        elif line.startswith((" ", "\t")) and line.strip() and cur["last"]:
            cur["fields"][cur["last"]] += "\n" + line.strip()
        elif line.strip():
            cur["order"].append("?")         # stray line outside a field = format error (reported by `card_problems`)
    close()
    return cards


def _all(root: Path | None = None) -> list[Card]:
    d = (root or REPO_ROOT) / DIR
    return [c for p in sorted(d.glob("*.md")) for c in parse_file(p, p.stem)] if d.is_dir() else []


def load(root: Path | None = None) -> dict[str, Card]:
    """All usage cards in the repo -> {capability id: Card}. A duplicate id: the later one wins; `problems` reports it."""
    return {c.id: c for c in _all(root)}


def card_problems(c: Card, cap=None) -> list[str]:
    """Format / length problems of one card (with `cap`, also checks parameter names and the expert file)."""
    errs: list[str] = []
    if tuple(c.order) != FIELDS:
        errs.append(f"{c.id}: fields must be exactly {'/'.join(FIELDS)} (in this order, no stray lines), got {'/'.join(c.order) or 'nothing'}")
    for f in FIELDS:
        if f in c.fields and not c.fields[f].strip():
            errs.append(f"{c.id}: field {f!r} is empty")
    if len(c.text) > CARD_MAX:
        errs.append(f"{c.id}: card has {len(c.text)} chars, exceeds {CARD_MAX} (trim, or move details into a knowledge card)")
    one = c.fields.get("Summary", "")
    if len(one) > ONELINE_MAX or "\n" in one:
        errs.append(f"{c.id}: Summary must be one line and <= {ONELINE_MAX} chars (now {len(one)})")
    if any(ch in one for ch in ";=|"):
        errs.append(f"{c.id}: Summary must not contain ; = | (the catalog index uses them as separators)")
    for ref in c.knowledge:
        if not KNOW_REF_RE.match(ref):
            errs.append(f"{c.id}: Related {ref!r} must be <expert>/<slug> or None")
    if cap is not None:
        if c.expert != cap.expert:
            errs.append(f"{c.id}: card belongs in {DIR}/{cap.expert}.md (the owning expert), found in {c.expert}.md")
        ps = c.fields.get("Params", "")
        miss = [p.name for p in cap.params if p.name not in ps]
        if miss:
            errs.append(f"{c.id}: Params does not mention parameter(s) {', '.join(miss)}")
        if not cap.params and "no params" not in ps.lower():
            errs.append(f"{c.id}: capability has no parameters; Params must say 'No params'")
    return errs


def problems(reg, root: Path | None = None) -> list[str]:
    """Config check: every enabled capability has a card that passes format / length checks; no card for a
    non-existent capability; no duplicates. Empty list = pass."""
    errs: list[str] = []
    seen: set[str] = set()
    for c in _all(root):
        if c.id in seen:
            errs.append(f"{c.id}: duplicate usage card")
        seen.add(c.id)
        cap = reg.capability(c.id)
        if cap is None:
            errs.append(f"{c.id}: no such capability (config/capabilities.toml); delete the section or fix the id")
            continue
        errs += card_problems(c, cap)
    for cap in reg.capabilities:
        if cap.status == "enabled" and cap.id not in seen:
            errs.append(f"{cap.id}: enabled capability is missing its runtime usage card -> add `## {cap.id}` to "
                        f"{DIR}/{cap.expert}.md (format: docs/design/usage-cards.md)")
    return errs


# ---------------------------------------------------------------- runtime

@lru_cache(maxsize=1)
def _cards() -> dict[str, Card]:
    try:
        return load()
    except OSError:
        return {}


def reload() -> None:
    _cards.cache_clear()
    _know.cache_clear()


def get(cid: str) -> Card | None:
    return _cards().get(cid)


def oneline(cap) -> str:
    """Catalog one-liner: from the card; without a card (should not happen, validation is red) fall back to the first
    clause of the title so the catalog never drops a capability."""
    c = get(cap.id)
    one = (c.fields.get("Summary") if c else "") or re.split(r"[(:(:;;]", cap.title, maxsplit=1)[0]
    return one.strip()[:ONELINE_MAX]


@lru_cache(maxsize=256)
def _know(ref: str) -> str:
    """Linked knowledge card -> one line "title -- summary", local cache only; if missing, a search hint."""
    m = KNOW_REF_RE.match(ref)
    if not m:
        return ""
    p = REPO_ROOT / "knowledge" / m.group(1) / f"{m.group(2)}.md"
    try:
        raw = p.read_text(encoding="utf-8")
        meta = tomllib.loads(raw.split("+++", 2)[1]) if raw.startswith("+++") else {}
        title, summ = str(meta.get("title", "")), str(meta.get("summary", ""))
        if title or summ:
            return f"  · knowledge {ref}: {title} -- {summ[:240]}"
    except (OSError, IndexError, tomllib.TOMLDecodeError):
        pass
    return f"  · knowledge {ref} (not cached locally; for the full text search the knowledge tool for {m.group(2)})"


def card_text(cid: str, knowledge: bool = True) -> str:
    """One capability's card (compact, without the ## heading) + linked knowledge summaries; no card = empty string."""
    c = get(cid)
    if c is None:
        return ""
    body = "\n".join(ln for ln in c.text.splitlines()[1:] if ln.strip())
    out = f"▶ {cid}\n{body}"
    if knowledge and c.knowledge:
        out += "\n" + "\n".join(x for x in (_know(r) for r in c.knowledge) if x)
    return out


def fallback_text(cap) -> str:
    """Fallback card when the real card cannot be read (should not happen; e.g. a runtime file error): registry info
    only. Write capabilities still get this first and are not executed."""
    ps = ", ".join(f"{p.name}{'' if p.required else '?'}:{p.type}" for p in cap.params) or "No params"
    return (f"▶ {cap.id} (usage card unavailable; registry info only)\n- Summary: {cap.title}\n- Params: {ps}"
            + (f"\n- Note: {cap.note}" if cap.note else ""))


def block(ids, knowledge: bool = True) -> str:
    """Usage-card block for these capabilities (deduplicated, order kept; those without a card are skipped)."""
    keep: list[str] = []
    for i in ids:
        if i not in keep and get(i) is not None:
            keep.append(i)
    if not keep:
        return ""
    return (MARK + " (injected by code: follow each card's params / pitfalls before calling; if a card says something"
            " can be looked up, never answer 'I don't know' or ask the owner for it)\n"
            + "\n\n".join(card_text(i, knowledge) for i in keep))
