# -*- coding: utf-8 -*-
"""Code gate: text sent to Alex ⛔ gains no new "回「X」" (reply X) request for a command (manual: docs/design/ask-buttons.md).

Scans string literals under src/ services/ bin/ node/ (not docstrings or tests), config/*.toml and the docs/usage/*.md injected into the bot; criterion `askwords.template_asks`.
A decision from him needs a button card (`services/feishu_bot/askcard.py` or another decision card, `decidegraph.WIRED_BUTTONS`).
The allow list holds only two kinds: not yet changed (with a follow-up item), and quotes of third-party words; a count mismatch (more = new, fewer = changed but entry kept) is red.
"""
from __future__ import annotations

import ast
import collections
import re
from pathlib import Path

import pytest

from gideon import askwords

REPO = Path(__file__).resolve().parents[1]
ROOTS = ("src", "services", "bin", "node")

#: (file, matched text) -> (count, why allowed: follow-up backlog id / "quote:")
# Chinese by design: matched texts and samples are the family-facing wording being checked.
ALLOW: dict[tuple[str, str], tuple[int, str]] = {
    ("services/deals_watch/zsxq.py", "回「{}"): (1, "quote: what the Zsxq API replied"),
    ("src/gideon/connectors/calendar_write.py", "回「做」"): (1, "bl-be6a4016"),
    ("src/gideon/deals/buy.py", "回「做」"): (2, "bl-5b18e7fe"),
    ("src/gideon/deals/buyplan.py", "回「取消」"): (1, "bl-5b18e7fe"),
    ("src/gideon/deals/buyplan.py", "回「做」"): (1, "bl-5b18e7fe"),
    ("src/gideon/deals/buytrack.py", "回「取消」"): (1, "bl-5b18e7fe"),
    ("src/gideon/deals/buytrack.py", "回「做」"): (1, "bl-5b18e7fe"),
    ("src/gideon/dev/dispatch.py", "说「恢复派活」"): (3, "bl-d52b52a7"),
    ("src/gideon/dev/selfheal.py", "说一声「重开这单」"): (1, "bl-d52b52a7"),
    ("src/gideon/dev/selfheal.py", "说「重开这单」"): (1, "bl-d52b52a7"),
    ("src/gideon/dev/swscan_global.py", "回复我「升」"): (1, "bl-a27c9a90"),
    ("src/gideon/gateway/turntools.py", "回「做」"): (1, "bl-b0c6a5d6"),
    ("src/gideon/idle/sell.py", "回「发吧」"): (2, "bl-86912659"),
    ("src/gideon/idle/sellflow.py", "回「发吧」"): (8, "bl-86912659"),       # image edits: moved verbatim from sell.py
    ("src/gideon/idle/sellflow.py", "说「发吧」"): (1, "bl-86912659"),
    ("src/gideon/idle/sellflow.py", "说「不卖了」"): (1, "bl-86912659"),
    ("src/gideon/idle/sellflow.py", "说「加上这几张」"): (1, "bl-86912659"),
}


def _literals(source: str):
    """String literals in the source (f-strings joined back, placeholders written {}); docstrings do not count (not sent to people)."""
    tree = ast.parse(source)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
        if isinstance(node, ast.JoinedStr):
            skip.update(id(v) for v in node.values)
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.value


def _files():
    for root in ROOTS:
        for path in sorted((REPO / root).rglob("*.py")):
            if not (path.name.startswith("test_") or path.name == "conftest.py" or {"tests", ".venv"} & set(path.parts)):
                yield path


def _config_text(path: Path) -> str:
    """Registry lines shown to the model / people; comments and on-device evidence (verified, historical wording) do not count."""
    return "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#") and not re.match(r"\s*verified\s*=", line))


def scan() -> collections.Counter:
    found: collections.Counter = collections.Counter()
    for path in _files():
        for text in _literals(path.read_text(encoding="utf-8")):
            found.update((path.relative_to(REPO).as_posix(), hit) for hit in askwords.template_asks(text))
    for path in sorted((REPO / "config").glob("*.toml")):
        found.update((path.relative_to(REPO).as_posix(), hit) for hit in askwords.template_asks(_config_text(path)))
    for path in sorted((REPO / "docs" / "usage").glob("*.md")):      # usage cards are injected into the bot: "he replies 「做」" and it promises exactly that
        found.update((path.relative_to(REPO).as_posix(), hit) for hit in askwords.template_asks(path.read_text(encoding="utf-8")))
    return found


def test_no_new_typed_reply_asks_in_outbound_text():
    # Red if: any text template newly asks him to type a word back; or an allowed entry was changed but not removed from the table
    found = scan()
    allowed = collections.Counter({k: n for k, (n, _why) in ALLOW.items()})
    new, stale = found - allowed, allowed - found
    assert not new, "these texts ask Alex to type a word back; use a button card (docs/design/ask-buttons.md):\n" + \
        "\n".join(f"  {p}: {hit} ×{n}" for (p, hit), n in sorted(new.items()))
    assert not stale, "entries in the allow list already changed, delete them:\n" + "\n".join(f"  {p}: {hit} ×{n}" for (p, hit), n in sorted(stale.items()))


def test_every_exemption_names_a_followup_or_a_quote():
    for key, (n, why) in ALLOW.items():
        assert n > 0 and (re.fullmatch(r"bl-[0-9a-f]{8}", why) or why.startswith("quote:")), (key, why)


@pytest.mark.parametrize("line", [
    'say("回「修」我就建单")',
    'say("要做请回复『可以』")',
    'say(f"处理好后说一声「重开这单」再接着派")',
    'say(f"没问题回「{word}」")',
    'msg = "回个修我就去登记"',
])
def test_gate_catches_new_asks(line):
    # violation samples for the gate itself: a lax criterion -> red
    assert any(askwords.template_asks(t) for t in _literals(line)), line


@pytest.mark.parametrize("line", [
    'def f():\n    """Alex 回「做」才建排期(历史说明)。"""\n',
    'say("点下面卡上的「确认」")',
    'say("要改直接说怎么改")',
    'say("星球回了「稍后再试」")',
])
def test_gate_ignores_docstrings_and_button_wording(line):
    assert not any(askwords.template_asks(t) for t in _literals(line)), line
