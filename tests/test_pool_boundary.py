# -*- coding: utf-8 -*-
"""Static check of the pool / Gideon split (rule safety.agent-via-runner):
the pool picks the account within a family, limit cooldowns, quota and credential delivery; Gideon only asks it for an account and reports the outcome back.
Call sites ⛔ rotate accounts / record cooldowns / carry limit phrase lists / read account credential files (like poolclient's import lock, this scans runtime syntax trees)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: a name (variable / function / attribute / class) like this = "local cooldown record / account rotation / limit phrase list"
BANNED_NAME = re.compile(
    r"(?<![A-Za-z0-9])(?:cooldown_until|cooled_until|cool_until|limited_until|(?:mark|set|record|save|load)_cooldowns?|account_cooldowns?"
    r"|rotate_acc\w*|next_account\w*|pick_next_acc\w*|round_robin|rr_index|LIMIT_RE|LIMIT_WORDS|LIMIT_PHRASES|RATE_LIMIT_RE|LIMIT_PATTERNS)(?![A-Za-z0-9])",
    re.I)
#: in a string constant = a local limit phrase list (limits are judged only by the pool's classify_text / classify_output)
LIMIT_PHRASE = re.compile(
    r"usage limit|hit your (?:usage )?limit|reached your (?:usage )?limit|out of (?:extra )?usage"
    r"|rate.limit.exceeded|quota.exceeded|exceeded your (?:current )?quota", re.I)
#: in a string constant = reading / writing an account credential file (the pool delivers them; Gideon only uses the path it gives)
CRED_FILE = re.compile(r"\.credentials\.json|\.oauth-token|oauth_creds\.json|\bauth\.json\b"
                       r"|\.config/model-accounts/(?!mcp\.key|registry\.json|gideon\.token)")
#: local cooldown state file
COOLDOWN_FILE = re.compile(r"cooldowns?\w*\.(?:json|jsonl|toml|db)", re.I)

#: exceptions: path -> (reason, backlog id). May only shrink.
ALLOW: dict[str, tuple[str, str]] = {
    "src/gideon/agents/poolcodex.py": ("the pool's auth.json is only symlinked / unlinked / mtime-compared, ⛔ content not read", "bl-39215d2d"),
    "src/gideon/agents/codex.py": ("auth.json symlinked into a throwaway CODEX_HOME is compared after the run (mtime / size only)", "bl-39215d2d"),
    "src/gideon/dev/relay.py": ("session cleanup deletes the auth.json symlink in the throwaway CODEX_HOME, content not read", "bl-39215d2d"),
    "src/gideon/dev/codexdev.py": ("whether the auth.json symlink in the session CODEX_HOME is still there (existence / target), content not read", "bl-39215d2d"),
    "src/gideon/dev/diskclean.py": ("list of protected file names for disk cleanup, content not read", "bl-4fd22c47"),
}


def _docstrings(tree) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def boundary_hits(text: str) -> list[str]:
    """Out-of-bounds points in one Python source: names (rotation / cooldown), strings (limit phrases / credential files / cooldown files). Comments and docstrings do not count."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    docs = _docstrings(tree)
    hits: list[str] = []
    for n in ast.walk(tree):
        ln = getattr(n, "lineno", "?")
        names: list[str] = []
        if isinstance(n, ast.Name):
            names = [n.id]
        elif isinstance(n, ast.Attribute):
            names = [n.attr]
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [n.name]
        elif isinstance(n, ast.arg):
            names = [n.arg]
        for nm in names:
            if BANNED_NAME.search(nm):
                hits.append(f"line {ln}: name {nm}: local account rotation / cooldown record / limit phrase list (belongs to the pool)")
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            for rx, why in ((LIMIT_PHRASE, "local limit phrase list (limits are judged only by the pool's classify_*)"), (CRED_FILE, "reads an account credential file (the pool delivers credentials)"),
                            (COOLDOWN_FILE, "local cooldown state file (cooldowns live in the pool)"), (BANNED_NAME, "local account rotation / cooldown record")):
                m = rx.search(n.value)
                if m:
                    hits.append(f"line {ln}: string contains {m.group(0)!r}: {why}")
    return sorted(set(hits))


def _runtime_py():
    for d in ("src", "services", "bin"):
        base = ROOT / d
        if not base.exists():
            continue
        for p in base.rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or "/tests/" in rel or p.name.startswith("test_") or p.name == "conftest.py":
                continue
            yield rel, p


def violations() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rel, p in _runtime_py():
        try:
            h = boundary_hits(p.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, OSError):
            continue
        if h:
            out[rel] = h
    return out


@pytest.mark.rule_fixture("safety.agent-via-runner")
def test_callers_do_not_rotate_cool_down_or_read_pool_credentials():
    # Red if: a call site rotates accounts / records cooldowns / carries limit phrases / reads credential files (accounts belong to the pool; Gideon only asks and reports)
    bad = {f: h for f, h in violations().items() if f not in ALLOW}
    assert not bad, "these runtime files cross the pool split (account pick / cooldown / limit judging / credentials all belong to the pool, see rules/safety/safety.agent-via-runner.md):\n" + \
        "\n".join(f"  {f}: {h}" for f, h in bad.items())


def test_allowlist_is_real_and_only_shrinks():
    from tests.test_agent_gate import backlog_known
    found = violations()
    for f, (why, backlog) in ALLOW.items():
        assert (ROOT / f).exists(), f"{f} in ALLOW no longer exists, delete it"
        assert why and backlog_known(backlog), f"{f} needs a reason and a real backlog id"
        assert f in found, f"{f} no longer crosses the line, remove it from ALLOW"


def test_detector_catches_violation_samples():
    # violation samples: local rotation, cooldown record, limit phrases, reading credentials, cooldown state file -> all red; going through the pool, comments and docstrings do not count
    bad = (
        "import re\n"
        "LIMIT_RE = re.compile('you.ve hit your usage limit')\n"                         # 2 (name + phrase list)
        "def next_account(accts):\n    return accts[idx]\n"                             # 3
        "cooled_until = {}\n"                                                           # 5
        "tok = open('/home/k/.claude/.credentials.json').read()\n"                      # 6
        "auth = Path.home() / '.codex' / 'auth.json'\n"                                 # 7
        "STATE = 'cooldowns.json'\n"                                                    # 8
        "ERR = 'Rate limit exceeded, retry later'\n"                                    # 9
    )
    lines = {h.split(":")[0] for h in boundary_hits(bad)}
    assert lines == {"line 2", "line 3", "line 5", "line 6", "line 7", "line 8", "line 9"}, lines
    good = ('"""Mentioning cooldown_until / auth.json / usage limit in docs does not count."""\n'
            "from gideon.agents import poolclient as PC\n# next_account in a comment does not count\n"
            "v = PC.judge_text(out, 'claude', 'tail')\ncool = PC.call('pool_status', {'family': 'claude'}).get('cooldowns')\n")
    assert boundary_hits(good) == []


def test_mutation_rotating_file_is_flagged():
    # Red if (mutation): adding a rotation function to runtime code -> detector must report; removing it (proper way: ask the pool) -> no report
    assert boundary_hits("def rotate_account(pool):\n    return pool[0]\n")
    assert not boundary_hits("def pick(pool):\n    return PC.call('flow_start', {})\n")
