# -*- coding: utf-8 -*-
"""Design-doc "off-the-shelf evaluation" gate (rule workflow.reuse-before-build + the general expert requirements in
`docs/design/expert-principles.md`): new things must come with design rationale, or the commit gate blocks.

## Rules (only what this commit **adds**; old docs aren't checked retroactively — old ones lacking these sections aren't wrong; same "only shrinks" ratchet idea)
Triggers (any):
1. a staged new (status A) `docs/design/*.md`;
2. `config/services.toml` has service ids not in HEAD;
3. a new (A) connector file `src/gideon/connectors/*.py` (`__init__.py` doesn't count).
Design docs checked: for 1, the newly added ones; for 2 and 3, "any `docs/design/*.md` added or changed in this commit" —
at least one must pass (the "matching design" of the service / connector); none -> blocked.

## What a design doc must contain (`#` sections whose titles contain the keywords; Chinese or English keywords both count)
- An "off-the-shelf evaluation" section (`现成方案评估` / "Off-the-shelf"): the four keywords candidates / maintenance /
  license / security, and a "conclusion" line choosing one of "use as-is / fork / build" with a reason of >= 6 chars
  (later on the same line).
- The four expert-principles sections: "source of truth", "derived" (how changing facts are derived), "fallback" (agent
  fallback), "what will change" (incl. what to do on errors). Keywords in the title suffice; content quality is for
  review, the gate only checks "not written".

Escape hatch: `Design-Eval: n/a — <reason>` in the commit message (>= 6 chars, logged as a waiver) — for internal
designs of tools / gates that involve no choice of solution; not a shortcut.
"""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

DESIGN_RE = re.compile(r"^docs/design/[^/]+\.md$")
CONNECTOR_RE = re.compile(r"^src/gideon/connectors/(?!__init__)[^/]+\.py$")
#: Keywords are matched in Chinese or English (case-insensitive for English): the design docs exist in both forms.
EVAL_KEYWORD = "Off-the-shelf evaluation"
EVAL_TITLE_KEYS = ("现成方案评估", "off-the-shelf")
#: (display name, keywords any of which must appear in the section body)
EVAL_FIELDS = (("candidates", ("候选", "candidate")), ("maintenance", ("维护", "maintain", "maintenance")),
               ("license", ("许可证", "license", "licence")), ("security", ("安全", "security")))
#: conclusion options (choose exactly one): use as-is / fork / build our own
VERDICTS = (("直接用", "use as-is", "use directly", "use it directly", "reuse"), ("fork",),
            ("自写", "build", "write our own", "implement ourselves", "self-built"))
#: the other four sections: (display name, title keywords — any one suffices)
PRINCIPLE_SECTIONS = (("Source of truth and periodic checks", ("真源", "source of truth")),
                      ("How changing facts are derived", ("推算", "deriv", "facts that change")),
                      ("Agent fallback", ("兜底", "fallback")),
                      ("What will change / what to do on errors", ("以后会变", "what will change", "what may change",
                                                                   "change / failure", "when it goes wrong", "when things break")))
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def _sections(text: str) -> list[tuple[str, str]]:
    """[(title, body)], the body running to the next heading of the same or higher level (subheadings are body). `#` inside fenced code isn't a heading."""
    heads: list[tuple[int, int, str]] = []
    lines = text.splitlines()
    fenced = False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):
            fenced = not fenced
            continue
        m = None if fenced else _HEADING.match(ln)
        if m:
            heads.append((i, len(m.group(1)), m.group(2).strip()))
    out = []
    for n, (i, lvl, title) in enumerate(heads):
        end = len(lines)
        for j, l2, _ in heads[n + 1:]:
            if l2 <= lvl:
                end = j
                break
        out.append((title, "\n".join(lines[i + 1:end])))
    return out


def eval_problems(text: str) -> list[str]:
    """What a design doc is missing (empty = passes)."""
    secs = _sections(text)
    problems: list[str] = []
    ev = [body for title, body in secs if _has_any(title, EVAL_TITLE_KEYS)]
    if not ev:
        problems.append(f"missing an \"{EVAL_KEYWORD}\" section (title containing that phrase; cover candidates, maintenance, license, security, conclusion)")
    else:
        body = "\n".join(ev)
        miss = [name for name, keys in EVAL_FIELDS if not _has_any(body, keys)]
        if miss:
            problems.append(f"\"{EVAL_KEYWORD}\" doesn't cover: {', '.join(miss)}")
        if not _has_verdict(body):
            problems.append(f"\"{EVAL_KEYWORD}\" has no valid conclusion: needs a line \"Conclusion: use as-is / fork / build\" with a reason of >= 6 chars")
    for name, keys in PRINCIPLE_SECTIONS:
        if not any(_has_any(title, keys) for title, _ in secs):
            problems.append(f"missing a \"{name}\" section (title containing \"{keys[1]}\"; see docs/design/expert-principles.md)")
    return problems


def _has_any(text: str, keys: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(k.lower() in low for k in keys)


def _has_verdict(body: str) -> bool:
    for ln in body.splitlines():
        m = re.search(r"(?:结论|conclusion|verdict)[*\s]*[::][*\s]*(.*)$", ln, re.I)
        if not m:
            continue
        rest = m.group(1).strip()
        low = rest.lower()
        hits = [opts for opts in VERDICTS if any(o.lower() in low for o in opts)]
        if len(hits) != 1:        # choose one of three: none or several (not chosen) don't count
            continue
        why = rest
        for o in sorted(hits[0], key=len, reverse=True):
            why = re.sub(re.escape(o), "", why, count=1, flags=re.I)
        why = re.sub(r"[\s*_`,,。.;;::—\-()()]+", "", why)
        if len(why) >= 6:
            return True
    return False


def _show(root: Path, ref: str) -> str | None:
    r = subprocess.run(["git", "-C", str(root), "show", ref], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _service_ids(text: str | None) -> set[str]:
    if not text:
        return set()
    try:
        return {s.get("id", "") for s in tomllib.loads(text).get("service", [])}
    except tomllib.TOMLDecodeError:
        return set()


def problems(root: Path, changes: list[tuple[str, str]]) -> list[str]:
    new_docs = [p for st, p in changes if st == "A" and DESIGN_RE.match(p)]
    touched_docs = [p for st, p in changes if st in "AM" and DESIGN_RE.match(p)]
    triggers: list[str] = []
    if any(p == "config/services.toml" for _, p in changes):
        added = (_service_ids(_show(root, ":config/services.toml"))
                 - _service_ids(_show(root, "HEAD:config/services.toml")))
        if added:
            triggers.append("newly registered services " + ", ".join(sorted(added)))
    new_conn = [p for st, p in changes if st == "A" and CONNECTOR_RE.match(p)]
    if new_conn:
        triggers.append("new connectors " + ", ".join(new_conn))
    out: list[str] = []
    for p in new_docs:
        text = _show(root, f":{p}") or ""
        out += [f"{p}:{x}" for x in eval_problems(text)]
    if triggers and not new_docs:
        # no new design doc: some design doc touched by this commit must pass
        ok = any(not eval_problems(_show(root, f":{p}") or "") for p in touched_docs)
        if not ok:
            out.append(f"{'; '.join(triggers)}, but this commit adds / changes no docs/design/*.md with the \"{EVAL_KEYWORD}\" and other sections "
                       "as the matching design")
    if out:
        out.append("-> evaluate off-the-shelf options first (see rules/workflow/workflow.reuse-before-build.md, "
                   "docs/design/expert-principles.md); for internal tool designs that truly involve no choice of solution, add "
                   "`Design-Eval: n/a — <reason>` to the commit message")
    return out
