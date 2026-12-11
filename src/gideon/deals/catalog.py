# -*- coding: utf-8 -*-
"""Deals KB catalog (index): the two-level "category -> object" catalog in config/deals_kb.toml.

Design decision: both KBs must have an index, and Elsa must never free-search the whole KB. All rules live here:
- `load`: validates the catalog (id format, no duplicates, every category has `other`, stale_days a positive int);
  a broken catalog raises -- never guess.
- `hits`: English matches whole words case-insensitively (Bell does not match Barbell); Chinese matches substrings.
- `route(text)`: question -> nodes (node alias hits first; when an object name exists in several categories, those whose
  category alias also matches rank first); only a category alias hit -> all nodes of that category.
- `is_deals_question`: a [gate] keyword hit, or merchant name + a word of its category, or merchant name + a [gate]
  reward word without personal words ("how much is the Amex new-member bonus") = a deals question (the answer may only come from the KB,
  enforced by the output gate).
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "deals_kb.toml"
ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
OTHER = "other"


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Node:
    id: str                 # <category>/<object>
    title: str              # e.g. "电信 › Rogers" (Chinese display title, "Telecom › Rogers")
    aliases: tuple[str, ...]
    category: str


@dataclass(frozen=True)
class Category:
    id: str
    title: str
    stale_days: int
    aliases: tuple[str, ...]
    nodes: tuple[Node, ...]


@dataclass(frozen=True)
class Catalog:
    categories: tuple[Category, ...]
    gate_keywords: tuple[str, ...]
    reward_words: tuple[str, ...] = ()
    personal_words: tuple[str, ...] = ()

    @property
    def nodes(self) -> tuple[Node, ...]:
        return tuple(n for c in self.categories for n in c.nodes)

    def node(self, nid: str) -> Node | None:
        return next((n for n in self.nodes if n.id == nid), None)

    def category(self, cid: str) -> Category | None:
        return next((c for c in self.categories if c.id == cid), None)

    def stale_days(self, nid: str) -> int:
        c = self.category(nid.split("/", 1)[0])
        if c is None:
            raise CatalogError(f"node {nid}: category not in catalog")
        return c.stale_days

    def resolve(self, ref: str) -> list[Node]:
        """node argument -> nodes: a node id / category id (all its nodes); unknown = []."""
        ref = (ref or "").strip().lower()
        n = self.node(ref)
        if n:
            return [n]
        c = self.category(ref)
        return list(c.nodes) if c else []

    def route(self, text: str) -> list[Node]:
        """Question -> nodes (located via the catalog, never a full-KB search). No hit = []."""
        cat_hit = {c.id for c in self.categories if hits(text, c.aliases)}
        named = [n for n in self.nodes if hits(text, n.aliases)]
        if named:
            pref = [n for n in named if n.category in cat_hit]
            return pref or named
        return [n for c in self.categories if c.id in cat_hit for n in c.nodes]

    def is_deals_question(self, text: str) -> bool:
        """A [gate] keyword hit, or a merchant name together with a word of its category ("Rogers phone plan"). A merchant or
        category word alone does not count ("Rogers bill", "the hotel booked for the trip" are everyday questions; matching
        them would let the output gate replace the answer with KB content). Merchant + reward word ("Amex new-member
        bonus") counts; a reward word alone or only with a category word does not ("what award did Mia get", "I found a
        gift card at the hotel"), nor does anything with personal-account words ("when do my Amex reward points post")."""
        if hits(text, self.gate_keywords):
            return True
        if any(hits(text, c.aliases) and any(hits(text, n.aliases) for n in c.nodes) for c in self.categories):
            return True
        if not hits(text, self.reward_words) or hits(text, self.personal_words):
            return False
        return any(hits(text, n.aliases) for n in self.nodes)     # needs a merchant name; category word + reward word is not enough ("I found a gift card at the hotel")

    def alias_words(self) -> set[str]:
        out = {k.lower() for k in self.gate_keywords}
        for c in self.categories:
            out |= {a.lower() for a in c.aliases}
            for n in c.nodes:
                out |= {a.lower() for a in n.aliases}
        return out


def _is_cjk(w: str) -> bool:
    return any("㐀" <= ch <= "鿿" for ch in w)


def hits(text: str, words) -> list[str]:
    """Words hit in text: English (incl. digits / spaces / hyphens) whole-word case-insensitive; Chinese as substrings."""
    t = (text or "").lower()
    out = []
    for w in words:
        lw = str(w).lower().strip()
        if not lw:
            continue
        if _is_cjk(lw):
            if lw in t:
                out.append(w)
        elif re.search(r"(?<![a-z0-9])" + re.escape(lw) + r"(?![a-z0-9])", t):
            out.append(w)
    return out


def _strs(v, where: str) -> tuple[str, ...]:
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise CatalogError(f"{where}: aliases / keywords must be a list of non-empty strings")
    return tuple(x.strip() for x in v)


def load(path: Path | None = None) -> Catalog:
    p = path or CONFIG
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise CatalogError(f"cannot read catalog {p.name}: {e}") from e
    g = d.get("gate") or {}
    gate = _strs(g.get("keywords", []), "[gate]")
    reward = _strs(g["reward_words"], "[gate] reward_words") if "reward_words" in g else ()
    personal = _strs(g["personal_words"], "[gate] personal_words") if "personal_words" in g else ()
    cats, seen = [], set()
    for c in d.get("category", []):
        cid = str(c.get("id", ""))
        if not ID_RE.match(cid) or cid in seen:
            raise CatalogError(f"invalid or duplicate category id: {cid!r}")
        seen.add(cid)
        sd = c.get("stale_days")
        if not isinstance(sd, int) or isinstance(sd, bool) or sd <= 0:
            raise CatalogError(f"category {cid}: stale_days must be a positive integer")
        title = str(c.get("title", "")).strip()
        if not title:
            raise CatalogError(f"category {cid} has no title")
        nodes, nseen = [], set()
        for n in c.get("node", []):
            nid = str(n.get("id", ""))
            if not ID_RE.match(nid) or nid in nseen:
                raise CatalogError(f"category {cid}: invalid or duplicate object id: {nid!r}")
            nseen.add(nid)
            nt = str(n.get("title", "")).strip()
            if not nt:
                raise CatalogError(f"node {cid}/{nid} has no title")
            nodes.append(Node(f"{cid}/{nid}", f"{title} › {nt}", _strs(n.get("aliases", []), f"{cid}/{nid}"), cid))
        if OTHER not in nseen:
            raise CatalogError(f"category {cid} needs an object with id = \"other\" (for entries that fit no specific object)")
        cats.append(Category(cid, title, sd, _strs(c.get("aliases", []), cid), tuple(nodes)))
    if not cats:
        raise CatalogError("catalog has no categories")
    return Catalog(tuple(cats), gate, reward, personal)
