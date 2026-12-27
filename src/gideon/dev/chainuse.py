# -*- coding: utf-8 -*-
"""Model call-order hard gate. Design decision: every model use goes Qwen -> Codex -> Claude,
whether or not family content is involved (there is no "family content stays on local Qwen" exception any more).

`agentuse` only watches `run_agent` (calls already going through the runner); this watches the opposite: places that **bypass the runner and touch the local Qwen client directly**
(`LocalLLM` / `local_llm` / `make_client` / `llm.chat(...)` / `make_llm` / `llm_factory`)。

- The chain implementation itself (`CHAIN_INTERNALS`) is not a bypass; every other file must be registered in `config/chain_exceptions.toml`.
- Kind `kind = "qwen_first"`: Qwen is called directly because Gideon's own tool loop must run (cloud tiers lack these tools);
  it **must** set `system_fallback`: the file that falls back to Codex -> Claude when Qwen is busy / unavailable (must really call run_agent).
- Kind `kind = "cloud_first"`: an **order exception** that demotes Qwen. The scanner recognizes
  "demoted order tuples" in source (only qwen / codex / agy / claude, containing qwen but not first; `demoted_in_text`);
  each such file must register cloud_first with `chain` (matching the source tuple exactly) and `approved` (Alex's dated quote and scope:
  code checks for "Alex", a YYYY-MM-DD date, a quote inside 「…」 and the scope, see `approved_problem`; domain sessions may register
  cloud_first for their own files, but the approval can never be left empty or made up).
  Chains of only codex / claude without qwen (review chain, repair sessions) are not demotions and are out of scope here.
- No n/a escape hatch; commitgate blocks commits that add a direct call site / demoted order the same way (`commitgate.chain_problems`).
Doc: `docs/design/agent-use-registry.md` (section "model call-order hard gate").
"""
from __future__ import annotations

import ast
import datetime as dt
import re
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .agentuse import _runtime_files, call_sites_in_text

EXC_FILE = "config/chain_exceptions.toml"
MIN_FIELD_CHARS = 10
KINDS = ("qwen_first", "cloud_first")
BACKENDS = ("qwen", "codex", "agy", "claude")       # for demoted order tuples; chains with agy count too

#: The chain implementation itself: defines LocalLLM / calls the three tiers in order in runner; not a bypass.
CHAIN_INTERNALS = {
    "src/gideon/agents/runner.py",
    "src/gideon/agents/qwen_tools.py",
    "src/gideon/gateway/llm.py",
    "src/gideon/dev/chainuse.py",
}

NAMES = {"LocalLLM", "OpenAICompatLLM", "make_client", "make_llm", "llm_factory"}
#: cloud_first `approved` must carry Alex's own words, in a Chinese-format record parsed below: "Alex YYYY-MM-DD" real date (not in the future) +
#: a quote inside 「」 with >= 4 non-space chars + the scope ("只用在 / 只用于 ..." = "only used in")
APPROVED_DATE_RE = re.compile(r"Alex\s*(20\d\d-\d\d-\d\d)(?!\d)")   # approval date right after Alex (old dates quoted in the text do not count)
APPROVED_QUOTE_RE = re.compile(r"「([^」]*)」")
#: The segment after 「只用在 …」 (up to the next ASCII / full-width comma, period, semicolon, enumeration comma or paren; an ASCII period
#: only counts when followed by whitespace / end, so the dot in `triage.py` does not) needs >= 2 word chars (`_scoped`)
APPROVED_SCOPE_RE = re.compile("(?:只|仅)用[在于]((?:[^,\uff0c\u3002;\uff1b\u3001()\uff08\uff09.]|\\.(?=\\S))*)")
QUOTE_MIN_CHARS = 4
#: Prefixes of the two "in code, not registered" problems() lines (the commit gate uses `problems(unregistered=False)` to drop them; never filter by text)
UNREG_DEMOTED = "these files demote Qwen (order exception) but are not registered as cloud_first"
UNREG_DIRECT = "these files bypass the runner and call local Qwen directly but are not registered"
RECEIVERS = {"llm", "local_llm"}


def direct_in_text(text: str) -> bool:
    """Does this source reference the local Qwen client directly (parse failure = no)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in NAMES:
            return True
        if isinstance(n, ast.Attribute) and n.attr in NAMES:
            return True
        if isinstance(n, ast.arg) and n.arg in NAMES:
            return True
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] == "local_llm":
            return True
        if isinstance(n, ast.Import) and any(a.name.split(".")[0] == "local_llm" for a in n.names):
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "chat":
            v = n.func.value
            name = v.id if isinstance(v, ast.Name) else v.attr if isinstance(v, ast.Attribute) else ""
            if name in RECEIVERS:
                return True
    return False


def demoted_orders(text: str) -> list[tuple[str, ...]]:
    """Order tuples / lists in source that demote Qwen (all qwen / codex / claude literals, >= 2 items, containing qwen but not first)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.Tuple, ast.List)) and len(n.elts) >= 2 and all(
                isinstance(e, ast.Constant) and e.value in BACKENDS for e in n.elts):
            order = tuple(e.value for e in n.elts)
            if "qwen" in order and order[0] != "qwen" and order not in out:
                out.append(order)
    return out


def demoted_in_text(text: str) -> bool:
    return bool(demoted_orders(text))


def demoted_sites(root: Path) -> dict[str, list[tuple[str, ...]]]:
    found = {}
    for rel, p in _runtime_files(root):
        if rel in CHAIN_INTERNALS:
            continue
        try:
            orders = demoted_orders(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if orders:
            found[rel] = orders
    return found


def direct_sites(root: Path) -> set[str]:
    found = set()
    for rel, p in _runtime_files(root):
        if rel in CHAIN_INTERNALS:
            continue
        try:
            if direct_in_text(p.read_text(encoding="utf-8")):
                found.add(rel)
        except (OSError, UnicodeDecodeError):
            continue
    return found


@dataclass(frozen=True)
class Exc:
    id: str
    file: str
    kind: str
    reason: str
    system_fallback: str
    chain: str = ""          # cloud_first: comma-separated order matching the source tuple
    approved: str = ""       # cloud_first: who approved when, and the scope


def load(root: Path) -> list[Exc]:
    path = root / EXC_FILE
    if not path.is_file():
        return []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return [Exc(*(str(r.get(k, "")) for k in ("id", "file", "kind", "reason", "system_fallback", "chain", "approved")))
            for r in data.get("exception", [])]


def _order(chain: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in chain.split(",") if x.strip())


def problems(root: Path, unregistered: bool = True) -> list[str]:
    """Registration gate. unregistered=False: omit the two "in code, not registered" lines (the commit gate judges those per commit, `commitgate.chain_problems`;
    never filter by message text -- an entry id can start with the same prefix and hide other errors)."""
    out: list[str] = []
    seen: dict[str, str] = {}
    dup = sorted(i for i, n in Counter(e.id for e in load(root) if e.id).items() if n > 1)
    if dup:
        out.append(f"{EXC_FILE}: duplicate id (one id per entry): " + ", ".join(dup))
    for e in load(root):
        tag = e.id or f"(no id, file={e.file!r})"
        if not e.id:
            out.append(f"{EXC_FILE}: an entry has no id (file={e.file!r})")
        if e.file in seen:
            out.append(f"{e.file} is registered twice ({seen[e.file]} and {e.id})")
        seen[e.file] = e.id
        if not e.file or not (root / e.file).is_file():
            out.append(f"{tag}: registered file={e.file!r} does not exist")
        if e.kind not in KINDS:
            out.append(f"{tag}.kind={e.kind!r} not allowed: exceptions only accept {KINDS} (must have a Codex->Claude fallback)")
        if len(e.reason.strip()) < MIN_FIELD_CHARS:
            out.append(f"{tag}.reason too short or empty (<{MIN_FIELD_CHARS} chars)")
        if e.kind == "cloud_first":
            out += _cloud_first_problems(root, e, tag)
            continue
        fb = root / e.system_fallback if e.system_fallback else None
        if fb is None or not fb.is_file() or not call_sites_in_text(fb.read_text(encoding="utf-8")):
            out.append(f"{tag}.system_fallback={e.system_fallback!r} is required and must be a file that really calls run_agent (where Qwen-busy falls back to Codex->Claude)")
    cloud = {e.file for e in load(root) if e.kind == "cloud_first"}
    demoted = demoted_sites(root)
    un_d = sorted(set(demoted) - cloud)
    if un_d and unregistered:
        out.append(UNREG_DEMOTED + " (config/chain_exceptions.toml; "
                   "set chain and approved = who approved when, and the scope): " + ", ".join(un_d))
    stale_d = sorted(cloud - set(demoted))
    if stale_d:
        out.append("these cloud_first registered files no longer contain a demoted order, remove them: " + ", ".join(stale_d))
    found = direct_sites(root)
    seen = {f: i for f, i in seen.items() if f not in cloud}
    un = sorted(found - set(seen))
    if un and unregistered:
        out.append(UNREG_DIRECT + " (config/chain_exceptions.toml; "
                   "direct calls are only allowed for Gideon tool loops with a Codex->Claude fallback; everything else goes through gideon.agents.runner): " + ", ".join(un))
    stale = sorted(f for f in seen if f not in found)
    if stale:
        out.append("these registrations no longer call Qwen directly, remove them: " + ", ".join(stale))
    return out


def _outside_quotes(text: str) -> str:
    """Strip quoted words inside 「…」 (depth-matched; a nested 「…「…」…」 is removed whole; an unmatched 「 runs to the end): dates and scope only count
    when written in the approval record itself (a "Alex 2026-..." mentioned inside the quote is not the approval date; stopping at the first 」 would leak the rest)."""
    out, depth = [], 0
    for ch in text:
        if ch == "「":
            depth += 1
        elif ch == "」" and depth:
            depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _real_date(text: str, today: dt.date) -> bool:
    """Every approval date right after Alex outside quotes must be a real date not after today, and there must be at least one (otherwise an old date
    quoted in the text could mask a future approval date)."""
    ds = APPROVED_DATE_RE.findall(_outside_quotes(text))
    try:
        return bool(ds) and all(dt.date.fromisoformat(d) <= today for d in ds)
    except ValueError:            # e.g. 2026-13-45 is not a real date
        return False


def _scoped(text: str) -> bool:
    return any(len(re.findall(r"\w", g)) >= 2 for g in APPROVED_SCOPE_RE.findall(_outside_quotes(text)))


def approved_problem(approved: str, today: dt.date | None = None) -> str:
    """What the cloud_first approval record lacks (empty = OK): >= 10 chars, "Alex", "Alex YYYY-MM-DD" real date (not in the future), a quote in 「…」
    (>= 4 non-space chars), and a scope (「只用在 / 只用于」 = "only used in"). Code only checks the format; whether the quote is genuine is up to review and Alex."""
    a = approved.strip()
    if len(a) < MIN_FIELD_CHARS:
        return f"too short or empty (<{MIN_FIELD_CHARS} chars): write Alex's dated quote 「…」 and the scope"
    today = today or dt.date.today()
    quoted = any(len("".join(q.split())) >= QUOTE_MIN_CHARS for q in APPROVED_QUOTE_RE.findall(a))
    miss = [w for w, ok in (("\"Alex\"", "Alex" in a), ("date (\"Alex YYYY-MM-DD\", a real date not in the future)", _real_date(a, today)),
                            (f"a quote inside 「…」 (>= {QUOTE_MIN_CHARS} non-space chars)", quoted),
                            ("scope (「只用在 …」 = only used in ...)", _scoped(a))) if not ok]
    return ("missing " + ", ".join(miss) + ": an order exception needs Alex's sign-off; record his own words in 「…」 and where it applies") if miss else ""


def _cloud_first_problems(root: Path, e: Exc, tag: str) -> list[str]:
    out = []
    order = _order(e.chain)
    if not order or set(order) - set(BACKENDS) or "qwen" not in order or order[0] == "qwen" or len(set(order)) != len(order):
        out.append(f"{tag}.chain={e.chain!r} invalid: cloud_first must give the full order that demotes Qwen (e.g. \"codex,claude,qwen\"); Qwen may not be removed")
    why = approved_problem(e.approved)
    if why:
        out.append(f"{tag}.approved {why}")
    p = root / e.file
    found = demoted_orders(p.read_text(encoding="utf-8")) if p.is_file() else []
    extra = [",".join(o) for o in found if o != order]
    if order and extra:      # one entry per file: a registered order plus another demoted order is not allowed
        out.append(f"{tag}: {e.file} also has an unregistered demoted order {extra} (registered: {e.chain!r}); one demoted order per file")
    if p.is_file() and order and order not in found:
        out.append(f"{tag}: registered order {e.chain!r} has no matching tuple in {e.file} (registration and code must match)")
    return out

