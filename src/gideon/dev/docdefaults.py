# -*- coding: utf-8 -*-
"""docdefaults — does a doc's "the default is X" match the code.

Aligned with a sibling harness's `lib/docdefaults.py` (design decision: port that harness's battle-tested hard gates).
The original 700+ lines handle hundreds of docs, hundreds of env keys and a mode mapping table; Gideon's docs are few, so
this is **minimal**: no mode-mapping leg, no `.env.example` leg, no content-addressed cache — only the core rule "a
'default' next to a key on one line must match the code". Design: `docs/design/test-hygiene.md`.

## Why (owner's words, from that harness's module docstring)
> Prose can say four things at once without erroring; a parity lock can't.

Gideon currently has `--nudge-idle-min` defaulting to 20, `AgentTask.tools` defaulting to `none`, and
`GIDEON_BACKLOG_STORE` meaning file mode when unset — sentences scattered over several docs; nothing reminds you to
update the docs when a code default changes, so sooner or later they diverge. Both Chinese ("默认") and English
("default") phrasings are recognized.

## Usage

    reg = build_registry()                       # values come from the code, not literals
    for path, text in docs:
        violations += scan_text(path, text, reg)

`single_default` = `None` means "this key has no single default" (no such key in the registry yet; the interface is kept for later).
Escape hatch: `<!-- docdefaults: ok(<real reason>) -->` on the line or within `pointer_window` lines; the reason must be non-empty.
"""
from __future__ import annotations

import dataclasses
import os
import re
import tempfile
from pathlib import Path
from typing import NamedTuple


class DefaultSpec(NamedTuple):
    name: str                          #: registered key / concept name (shown to people in errors)
    source: str                        #: single source of truth (exact path, printed in errors)
    mention_tokens: tuple[str, ...]    #: words recognizing "this sentence talks about this key"
    pointers: tuple[str, ...]          #: when the value can't be extracted, the doc must name one of these to count as "anchored"
    single_default: str | None         #: taken from code; None = no single default (the leg doesn't handle such keys yet)
    near_chars: int = 60               #: how many chars from the mention token "default" may be to count as asserting it
    pointer_window: int = 3            #: the anchor / escape hatch may sit within N lines below


class Violation(NamedTuple):
    path: str
    lineno: int
    key: str
    kind: str           # stale-default | restated-default-without-pointer
    detail: str
    line: str


#: The word "default" followed by the claimed value; Chinese ("默认") and English ("default", "defaults to", "default is"…).
#: For English only a backticked value or a number is extracted (a bare word after "default" is usually prose, not a value).
_CLAIM = re.compile(
    r"默认(?:值|为|是|:|=|：)?\s*(?:\*\*|\*)?\s*(?:`(?P<q>[^`]*)`|(?P<val>[A-Za-z0-9_.~/-]+))"
    r"|[Dd]efault(?:s to| is| to| of| value is| value)?\s*[:=]?\s*(?:\*\*|\*)?\s*(?:`(?P<q2>[^`]*)`|(?P<val2>\d+)\b)")
_KV_AFTER = re.compile(r"\s*=\s*[`\"']?(?P<val>[^`\"'\s()（）,，;、]+)")
_PRAGMA = re.compile(r"docdefaults:\s*ok\(([^)]+)\)")
_DEFAULT_WORD = re.compile(r"默认|\b[Dd]efaults?\b")


def _clean(v: str) -> str:
    return (v or "").strip().strip("`*\"'").rstrip("。,，;:)）.")


def _norm(v: str) -> str:
    v = _clean(v)
    if re.fullmatch(r"-?\d+\.0", v):
        v = v[:-2]
    return v.lower()


def _values_match(claimed: str, code: str) -> bool:
    return _norm(claimed) == _norm(str(code))


def default_claim(line: str, spec: DefaultSpec,
                  registry: dict[str, DefaultSpec] | None = None) -> tuple[str | None, bool]:
    """-> `(default value asserted on this line | None, whether this line asserts this key's default)`.

    Rule: a mention token is present and "默认 / default" falls within `near_chars` before or after it -> "asserting".
    How the value is extracted (two shapes, first match wins):
      (1) **`KEY=value` right after the token** (e.g. `` `GIDEON_BACKLOG_STORE=file` ``): the token is immediately followed by `=value`;
      (2) **a bare value after "default"** (e.g. "default `none`", "default 20"): a backticked string, or an ASCII word / number.
    Not extractable -> `(None, True)`; the caller (`scan_text`) then requires an anchor near the line.

    One line may pack **several keys' own** "defaults" (this module's own design note did, causing a real false red):
    **nearest attribution** (only when `registry` is given, aligned with that harness's `mode_claims` rule) — if a
    "default" is closer to **another registered key** than to this token, it's not about this token; try the next nearest;
    all blocked -> "this line doesn't assert this key" (`asserts=False`); never force it onto a nearby sentence that belongs to another key.
    """
    text = line or ""
    others: list[tuple[int, int]] = []
    for other in (registry or {}).values():
        if other.name == spec.name:
            continue
        for t in other.mention_tokens:
            others += [(om.start(), om.end()) for om in re.finditer(re.escape(t), text)]
    for tok in spec.mention_tokens:
        for m in re.finditer(re.escape(tok), text):
            lo, hi = max(0, m.start() - spec.near_chars), min(len(text), m.end() + spec.near_chars)
            window = text[lo:hi]
            hits = list(_DEFAULT_WORD.finditer(window))
            if not hits:
                continue
            kv = _KV_AFTER.match(text, m.end())
            if kv:
                return _clean(kv.group("val")), True
            mid = (m.start() + m.end()) / 2 - lo
            for h in sorted(hits, key=lambda h: abs((h.start() + h.end()) / 2 - mid)):
                abs_pos = lo + h.start()
                d_mine = min(abs(abs_pos - m.start()), abs(abs_pos - m.end()))
                if others and min(min(abs(abs_pos - os), abs(abs_pos - oe)) for os, oe in others) < d_mine:
                    continue                            # closer to "another key": this "default" isn't about me
                c = _CLAIM.match(text, abs_pos)          # must directly follow "default", not half a sentence away
                if c:
                    val = next(g for g in (c.group("q"), c.group("val"), c.group("q2"), c.group("val2")) if g is not None)
                    return _clean(val), True
                return None, True
    return None, False


def scan_text(path: str, text: str, registry: dict[str, DefaultSpec]) -> list[Violation]:
    """Whole doc -> list of violations. Windows with a valid escape hatch (`docdefaults: ok(<real reason>)`) are skipped entirely."""
    text = text or ""
    lines = text.splitlines()
    candidates = [s for s in registry.values() if any(t in text for t in s.mention_tokens)]
    out: list[Violation] = []
    for i, line in enumerate(lines):
        for spec in candidates:
            if not any(t in line for t in spec.mention_tokens):
                continue
            window = "\n".join(lines[i:i + 1 + spec.pointer_window])
            m = _PRAGMA.search(window)
            if m and m.group(1).strip():
                continue
            claimed, asserts = default_claim(line, spec, registry)
            if not asserts:
                continue
            if claimed is not None:
                if spec.single_default is not None and not _values_match(claimed, spec.single_default):
                    out.append(Violation(
                        path, i + 1, spec.name, "stale-default",
                        f"doc says {spec.name} defaults to `{claimed}`, code says `{spec.single_default}` (single source of truth {spec.source})",
                        lines[i].strip()))
                continue
            if not any(p in window for p in spec.pointers):
                out.append(Violation(
                    path, i + 1, spec.name, "restated-default-without-pointer",
                    f"asserts the default of {spec.name} but the value can't be extracted and there's no pointer to the single source of truth — code default `{spec.single_default}`; "
                    f"leave an anchor: {' / '.join(spec.pointers[:2])}", lines[i].strip()))
    return out


def format_violation(v: Violation) -> str:
    return f"{v.path}:{v.lineno} [{v.kind}] {v.key} — {v.detail}\n      at: {v.line[:160]}"


# ================================================================ registry (values taken from code)

def _agent_task_tools_default() -> str:
    from gideon.agents.base import AgentTask
    return next(f.default for f in dataclasses.fields(AgentTask) if f.name == "tools")


def _backlog_store_default() -> str:
    """Where it really lands when `GIDEON_BACKLOG_STORE` is unset and there's no `config/backlog.toml` — runs
    `backlogdb.load_conf` once for real (empty temp dir, env override temporarily cleared) instead of copying the literal "file"."""
    from . import backlogdb as BD
    old = os.environ.pop(BD.STORE_ENV, None)
    try:
        with tempfile.TemporaryDirectory() as d:
            conf = BD.load_conf(Path(d))
    finally:
        if old is not None:
            os.environ[BD.STORE_ENV] = old
    return "file" if conf is None else "db"


def _dispatch_nudge_idle_min_default() -> str:
    """argparse default of `--nudge-idle-min` for `dispatch run/queue/start` — parsed for real, not a copied literal."""
    from . import cli as CLI
    ns = CLI.build_parser().parse_args(["dispatch", "run", "bl-docdefaults-probe"])
    v = ns.nudge_idle_min
    return str(int(v)) if float(v).is_integer() else str(v)


def build_registry() -> dict[str, DefaultSpec]:
    return {
        "AgentTask.tools": DefaultSpec(
            name="AgentTask.tools",
            source="dataclass field default of gideon.agents.base.AgentTask",
            mention_tokens=("AgentTask.tools",),
            pointers=("gideon.agents.base", "agents/base.py", "agents-usage"),
            single_default=_agent_task_tools_default(),
        ),
        "GIDEON_BACKLOG_STORE": DefaultSpec(
            name="GIDEON_BACKLOG_STORE",
            source="gideon.dev.backlogdb.load_conf (where an empty config lands)",
            mention_tokens=("GIDEON_BACKLOG_STORE",),
            pointers=("backlogdb.load_conf", "backlogdb.py"),
            single_default=_backlog_store_default(),
        ),
        "--nudge-idle-min": DefaultSpec(
            name="--nudge-idle-min",
            source="the dispatch run/queue/start subcommands of gideon.dev.cli.build_parser()",
            mention_tokens=("--nudge-idle-min",),
            pointers=("dispatch run", "dispatch queue", "dispatch start", "cli.py"),
            single_default=_dispatch_nudge_idle_min_default(),
        ),
    }
