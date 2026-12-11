# -*- coding: utf-8 -*-
"""Jargon glossary read/write API: when a local model consults on slang / abbreviations it **checks the table
first, asks the cloud only on a miss, and writes what it learned back**.

- Two sources, curated first, then auto:
  1. curated seed `config/glossary.toml` (versioned; read if present, else empty). Domain experts pass their own
     seed via `Glossary(seed=...)` (the deals expert uses `config/deals_glossary.toml`);
  2. learned entries `<state dir>/glossary/learned.json` (auto-filled by the runner on this host;
     `status = auto` = auto-filled, pending review).
- Write-back only touches 2: a term already present in either source (term or alias, normalized by `norm`) is not
  written again; writes hold a file lock and use atomic rename.
- Validation is code, not prompt: `entry_problem` -- term 1-40 chars, meaning 2-300 chars, sources must be http(s)
  links, auto entries must name the answering backend.
Design doc: docs/design/agents-consult.md.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import time
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .base import state_dir, write_private

TERM_MAX = 40
MEANING_MIN, MEANING_MAX = 2, 300
SOURCES_MAX = 5
URL_RE = re.compile(r"^https?://\S{3,300}$")
_TRIM = " \t\r\n\"'“”‘’「」『』《》()()[]【】:,。,.;;!?!?"


def norm(term: str) -> str:
    """Lookup normalization: NFKC (full-width -> half-width), casefold, collapse whitespace, strip surrounding quotes / brackets / punctuation."""
    t = unicodedata.normalize("NFKC", str(term or "")).casefold()
    return " ".join(t.split()).strip(_TRIM)


@dataclass(frozen=True)
class Entry:
    term: str
    meaning: str
    aliases: tuple[str, ...] = ()
    context: str = ""                      # where the term is used (US cards / CA cards / forum / chat group ...)
    sources: tuple[str, ...] = ()          # source links
    status: str = "curated"                # curated = human-reviewed seed; auto = learned via consult, pending review
    learned_by: str = ""                   # auto entries: which backend answered (codex / agy / claude)
    learned_for: str = ""                  # auto entries: which task encountered it
    first_seen: str = ""                   # YYYY-MM-DD

    def all_keys(self) -> set[str]:
        return {k for k in (norm(self.term), *(norm(a) for a in self.aliases)) if k}

    def as_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["aliases"], d["sources"] = list(self.aliases), list(self.sources)
        return d

    def render(self) -> str:
        # Injected into Chinese consult prompts for the local model (Chinese by design).
        bits = [f"{self.term}:{self.meaning}"]
        if self.aliases:
            bits.append("别名 " + " / ".join(self.aliases))
        if self.context:
            bits.append("语境 " + self.context)
        if self.sources:
            bits.append("出处 " + " ".join(self.sources[:3]))
        if self.status == "auto":
            bits.append("(自动补,待复核)")
        return ";".join(bits)


def _entry(d: dict, status: str) -> Entry | None:
    if not isinstance(d, dict) or not str(d.get("term") or "").strip() or not str(d.get("meaning") or "").strip():
        return None
    aliases = d.get("aliases") or ()
    sources = d.get("sources") or ()
    return Entry(term=str(d["term"]).strip(), meaning=str(d["meaning"]).strip(),
                 aliases=tuple(str(a).strip() for a in aliases if str(a).strip()) if isinstance(aliases, list) else (),
                 context=str(d.get("context") or ""),
                 sources=tuple(str(s) for s in sources if URL_RE.match(str(s))) if isinstance(sources, list) else (),
                 status=str(d.get("status") or status), learned_by=str(d.get("learned_by") or ""),
                 learned_for=str(d.get("learned_for") or ""), first_seen=str(d.get("first_seen") or ""))


def entry_problem(e: Entry) -> str:
    """Why an entry to be written back is invalid; valid -> ""."""
    if not (1 <= len(e.term.strip()) <= TERM_MAX) or not norm(e.term):
        return f"term must be 1-{TERM_MAX} chars"
    if not (MEANING_MIN <= len(e.meaning.strip()) <= MEANING_MAX):
        return f"meaning must be {MEANING_MIN}-{MEANING_MAX} chars"
    if any(not URL_RE.match(s) for s in e.sources) or len(e.sources) > SOURCES_MAX:
        return f"sources must be http(s) links, at most {SOURCES_MAX}"
    if e.status == "auto" and not e.learned_by:
        return "auto entries must record which backend answered (learned_by)"
    return ""


def default_seed() -> Path:
    from ..config import REPO_ROOT
    return REPO_ROOT / "config" / "glossary.toml"


def default_learned() -> Path:
    return state_dir() / "glossary" / "learned.json"


class Glossary:
    def __init__(self, seed: Path | None = None, learned: Path | None = None, now=time.time):
        self.seed_path = seed if seed is not None else default_seed()
        self.learned_path = learned if learned is not None else default_learned()
        self.now = now

    def _seed(self) -> list[Entry]:
        try:
            d = tomllib.loads(self.seed_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return []
        return [e for x in d.get("term") or [] if (e := _entry(x, "curated"))]

    def _learned_raw(self, strict: bool = False) -> list[dict]:
        """Auto-filled entries; missing file = empty. Unreadable / corrupt: lookups treat it as empty (never block
        consulting), while `strict` (before a write) raises ValueError -- never atomically replace the whole old table
        with one new term."""
        try:
            d = json.loads(self.learned_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as e:
            if strict:
                raise ValueError(f"glossary unreadable / corrupt, not overwriting ({type(e).__name__}): {self.learned_path}") from e
            return []
        if strict and not (isinstance(d, dict) and isinstance(d.get("entries"), list)):
            raise ValueError(f"glossary has the wrong shape, not overwriting: {self.learned_path}")
        rows = d.get("entries") if isinstance(d, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def entries(self) -> list[Entry]:
        return self._seed() + [e for r in self._learned_raw() if (e := _entry(r, "auto"))]

    def lookup(self, term: str) -> Entry | None:
        """Match by term or alias (curated first); none -> None."""
        k = norm(term)
        if not k:
            return None
        return next((e for e in self.entries() if k in e.all_keys()), None)

    def learn(self, e: Entry) -> tuple[bool, str]:
        """Write back an auto entry -> (written?, reason). Existing term / alias -> skip; invalid -> skip."""
        e = dataclasses.replace(e, status="auto", first_seen=e.first_seen or time.strftime("%Y-%m-%d", time.gmtime(self.now())))
        why = entry_problem(e)
        if why:
            return False, why
        self.learned_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.learned_path.with_name(self.learned_path.name + ".lock")
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)          # hold the lock across read-modify-write: two tasks learning the same term write it once
            if any(self.lookup(k) for k in (e.term, *e.aliases)):
                return False, "term already in glossary"
            try:
                rows = self._learned_raw(strict=True) + [e.as_dict()]
            except ValueError as ex:
                return False, str(ex)[:120]
            write_private(self.learned_path, json.dumps({"entries": rows}, ensure_ascii=False, indent=1))
        finally:
            os.close(fd)
        return True, ""
