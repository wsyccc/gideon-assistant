# -*- coding: utf-8 -*-
"""Deals source table (design: docs/design/deals-answer.md; registry: config/deals_sources.toml).

Design decision: before answering a deals question, every source in this table must be consulted in order; sources
that are not connected or failed must be named in the answer, never silently skipped. A "is there a method / how do I
do it" question wants the most workable approach *now* -> live sources first, knowledge base only for background.
Everything here is decided in code:
- `load()`: read + validate the table (unique names that don't contain each other - the exit gate matches names
  verbatim; connected sources need a searcher, pending ones need a reason and a ticket).
- `qtype(question)`: method (how to / any method) / validity (still valid / deadline) / list (what offers exist).
- `Table.plan(qtype)`: query order for that question type (method: live first, KB last; otherwise reversed). Every
  source is included, pending ones too (so the answer can name them).
- `said(table, results)`: plain-language (Chinese) summary of which sources were / were not checked;
  `unnamed(text, ...)`: exit-gate check for sources the answer failed to name.
results = {source id: {"status": ok / failed / skipped / pending, "why": reason not checked, "note": what was checked (optional)}}.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "deals_sources.toml"
QTYPES = ("method", "validity", "list")
KINDS = ("live", "kb")
STATUSES = ("connected", "pending")
RESULT = ("ok", "failed", "skipped", "pending")
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")
TICKET_RE = re.compile(r"bl-[0-9a-f]{8}")
NAME_MAX, WHY_MAX, NOTE_MAX = 12, 12, 40
#: Names / reasons go verbatim into the plain-language answer: no paths, file names or underscore codes (what plainout.JARGON_RE covers)
NAME_BAD_RE = re.compile(r"[/_`\\]|\.(?:py|toml|json|md)\b")
#: Unchecked sources follow this word in the answer (`said` writes it, `unnamed` parses it). Matched together with the
#: colon so an earlier "没查到" (found nothing) is not mistaken for the boundary. Chinese by design (owner-facing).
MISSED_WORD = "没查"
MISSED_MARK = MISSED_WORD + ":"

#: "Is there a method / how do I do it now" questions (Chinese by design: parses the owner's question), e.g. how to get a
#: card's StubHub credit reimbursed -> wants the most workable approach now. Excludes "how to apply / what to do":
#: those are knowledge-base drill-down steps (offer=O<n>).
METHOD_RE = re.compile(
    r"怎么(?:才能|样才能|样)?(?:撸|薅|弄|拿|报销|用|玩|刷|搞|套|兑|变现|操作)|如何(?:撸|薅|拿|报销|用|玩|刷|操作)"
    r"|(?:有没有|有啥|有什么|求)[^。?？!！\n]{0,24}?(?:方法|办法|玩法|做法|路子|技巧|攻略|门路|可行)"
    r"|(?:撸|薅)(?:出来|得出来|得到)|(?:能不能|还能|可以|能)(?:撸|薅)|最(?:可行|好|稳)的(?:方法|办法|玩法|做法)"
    r"|可行的(?:方法|办法|玩法|做法)|怎么做(?:才|能|最)"
    r"|(?<![A-Za-z])DPs?(?![A-Za-z])|data ?points?|how (?:to|do|can)", re.I)
#: Validity / "is it still on" questions (Chinese by design)
VALIDITY_RE = re.compile(r"有效期|截止|过期|还有效|失效|到期|什么时候结束|哪天结束|还能用吗|还在吗|还有吗"
                         r"|(?<![A-Za-z])(?:expire[sd]?|ends?)(?![A-Za-z])", re.I)


class SourceError(ValueError):
    """The source table cannot be read or is malformed."""


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    how: str
    fits: tuple[str, ...]
    freshness: str
    kind: str
    status: str
    searcher: str = ""
    why: str = ""
    ticket: str = ""

    @property
    def connected(self) -> bool:
        return self.status == "connected"


@dataclass(frozen=True)
class Table:
    sources: tuple[Source, ...]

    def get(self, sid: str) -> Source | None:
        return next((s for s in self.sources if s.id == sid), None)

    def plan(self, qt: str) -> list[Source]:
        """Query order for this question type: method -> live sources first, KB last (latest workable method wanted;
        the KB only adds background); validity / list -> KB first. Within a kind, sources that fit the type come
        first, then table order. Every source in the table is included."""
        first = ("live", "kb") if qt == "method" else ("kb", "live")
        order = {s.id: i for i, s in enumerate(self.sources)}
        return sorted(self.sources, key=lambda s: (first.index(s.kind), qt not in s.fits, order[s.id]))

    def brief(self) -> list[dict]:
        """Table summary for Elsa (the `sources` of a deals.search result): name, status, pending reason, fits, freshness."""
        return [{"name": s.name, "status": s.status, **({"why": s.why} if s.why else {}), "fits": list(s.fits),
                 "freshness": s.freshness} for s in self.sources]


def _str(d: dict, k: str, where: str, *, need: bool = True) -> str:
    v = d.get(k, "")
    if not isinstance(v, str) or (need and not v.strip()):
        raise SourceError(f"{where}: {k} must be a non-empty string")
    return v.strip()


def parse(raw: dict) -> Table:
    rows = raw.get("source") if isinstance(raw, dict) else None
    if not isinstance(rows, list):                      # valid TOML like `source = 1` must not leak a TypeError and break lookups
        raise SourceError("source table needs a [[source]] list")
    out: list[Source] = []
    for i, d in enumerate(rows):
        where = f"[[source]] #{i + 1}"
        if not isinstance(d, dict):
            raise SourceError(f"{where} is not a table")
        sid = _str(d, "id", where)
        if not ID_RE.fullmatch(sid):
            raise SourceError(f"{where}: id {sid!r} may only contain lowercase letters, digits and hyphens")
        where = f"source {sid}"
        name = _str(d, "name", where)
        if len(name) > NAME_MAX or NAME_BAD_RE.search(name):
            raise SourceError(f"{where}: name must be a plain short name of <= {NAME_MAX} chars (named in answers); no paths / underscore codes")
        fits = d.get("fits")
        if not isinstance(fits, list) or not fits or any(f not in QTYPES for f in fits):
            raise SourceError(f"{where}: fits must be a non-empty list of {'/'.join(QTYPES)}")
        kind, status = _str(d, "kind", where), _str(d, "status", where)
        if kind not in KINDS or status not in STATUSES:
            raise SourceError(f"{where}: kind must be {'/'.join(KINDS)}, status must be {'/'.join(STATUSES)}")
        searcher, why = _str(d, "searcher", where, need=False), _str(d, "why", where, need=False)
        ticket = _str(d, "ticket", where, need=False)
        if status == "connected" and (not searcher or why):
            raise SourceError(f"{where}: connected sources need a searcher (the background-job lookup) and no why")
        if status == "pending" and (searcher or not why or len(why) > WHY_MAX or NAME_BAD_RE.search(why)
                                    or not TICKET_RE.fullmatch(ticket)):
            raise SourceError(f"{where}: pending sources need a why (<= {WHY_MAX} plain chars, named in answers) and a ticket (backlog item to connect it), and no searcher")
        out.append(Source(sid, name, _str(d, "how", where), tuple(fits), _str(d, "freshness", where), kind, status,
                          searcher, why, ticket))
    if not out:
        raise SourceError("source table is empty")
    ids, names = [s.id for s in out], [s.name for s in out]
    if len(set(ids)) != len(ids) or len(set(names)) != len(names):
        raise SourceError("duplicate source id / name")
    for a in names:                                     # exit gate matches names verbatim: a name inside another is ambiguous
        for b in names:
            if a != b and a in b:
                raise SourceError(f"source name {a!r} is part of {b!r}; the exit gate cannot tell them apart, rename one")
    return Table(tuple(out))


def load(path: Path | None = None) -> Table:
    try:
        raw = tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SourceError(f"cannot read source table: {type(e).__name__}") from None
    return parse(raw)


def qtype(question: str) -> str:
    """method / validity / list (see METHOD_RE / VALIDITY_RE); a question matching both is method (latest approach matters more)."""
    q = question or ""
    if METHOD_RE.search(q):
        return "method"
    if VALIDITY_RE.search(q):
        return "validity"
    return "list"


# ---------------------------------------------------------------- checked / not checked -> plain language / exit gate

# Owner-facing default reasons (Chinese by design).
DEFAULT_WHY = {"failed": "这次没查成", "skipped": "这次没法查", "pending": "还没接通"}


def results_of(table: Table, results: dict | None) -> dict[str, dict]:
    """One result per table source. Missing entries: pending sources use the table reason; connected ones are
    recorded as "not checked this time" (never treated as checked)."""
    res = results if isinstance(results, dict) else {}
    out = {}
    for s in table.sources:
        r = res.get(s.id)
        if not isinstance(r, dict) or r.get("status") not in RESULT:
            r = {"status": "pending", "why": s.why} if not s.connected else {"status": "skipped", "why": "这次没查"}
        out[s.id] = r
    return out


def _short(text, cap: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= cap and not NAME_BAD_RE.search(t) else ""


def _why(s: Source, r: dict) -> str:
    st = r.get("status")
    if st == "pending":
        return _short(r.get("why"), NOTE_MAX) or s.why or DEFAULT_WHY["pending"]
    return _short(r.get("why"), NOTE_MAX) or DEFAULT_WHY.get(st, "这次没查")


def split(table: Table, results: dict | None) -> tuple[list[str], list[str]]:
    """-> (checked "name(what)", unchecked "name(reason)"), in table order. Over-long or path-like reasons / notes fall
    back to the default wording."""
    did, missed = [], []
    rs = results_of(table, results)
    for s in table.sources:
        r = rs[s.id]
        if r["status"] == "ok":
            note = _short(r.get("note"), NOTE_MAX)
            did.append(f"{s.name}({note})" if note else s.name)
        else:
            missed.append(f"{s.name}({_why(s, r)})")
    return did, missed


def said(table: Table, results: dict | None, lead: str = "查了") -> str:
    """Owner-facing Chinese line "查了:A(…)、B;没查:C(…)、D(…)" (checked: …; not checked: …); if all were checked it ends
    with "总表里的来源都查了" (all sources in the table were checked).
    lead = verb of the first half."""
    did, missed = split(table, results)
    head = f"{lead}:{'、'.join(did)}" if did else ""
    tail = MISSED_MARK + "、".join(missed) if missed else "总表里的来源都查了"
    return ";".join(x for x in (head, tail) if x)


def unnamed(text: str, table: Table, results: dict | None) -> list[str]:
    """Exit gate: source names missing or misplaced in the answer. Checked sources must appear before the "没查" (not checked) marker;
    pending / failed ones must appear after it verbatim as "name(reason)" (a bare name, or a wrong reason, does not
    count) and must not appear before it (that would claim they were checked). No marker while some source was not
    checked -> all of those count as missing."""
    t = text or ""
    cut = t.find(MISSED_MARK)
    before, after = (t, "") if cut < 0 else (t[:cut], t[cut:])
    out = []
    rs = results_of(table, results)
    for s in table.sources:
        r = rs[s.id]
        if r["status"] == "ok":
            if s.name not in before:
                out.append(s.name)
            continue
        said_it = f"{s.name}({_why(s, r)})"
        # Mentioned again later ("…WeChat group (not authorized yet). I also checked the WeChat group") = self-contradiction
        if said_it not in after or s.name in before or s.name in after.replace(said_it, ""):
            out.append(s.name)
    return out


def clean_results(table: Table, results: dict | None) -> dict[str, dict]:
    """Keep only status + plain reason / note (goes into Elsa's tool result; raw backend error details must not reach the model context)."""
    out = {}
    for s in table.sources:
        r = results_of(table, results)[s.id]
        out[s.id] = ({"status": "ok", **({"note": _short(r.get("note"), NOTE_MAX)} if _short(r.get("note"), NOTE_MAX) else {})}
                     if r["status"] == "ok" else {"status": r["status"], "why": _why(s, r)})
    return out
