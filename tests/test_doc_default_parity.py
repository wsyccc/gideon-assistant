# -*- coding: utf-8 -*-
"""Doc "default X" <-> code parity. Rules in `gideon.dev.docdefaults` (hand-written registry, values taken from code);
each assertion states "what change turns it red". Doc sentences are tested in English and in the original Chinese phrasing (both are recognized).
"""
from __future__ import annotations

from pathlib import Path

from gideon.dev import docdefaults as DD

ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / "AGENTS.md", ROOT / "REVIEW_GUIDE.md", *ROOT.glob("docs/**/*.md")]


# ================================================================ unit tests of the rules

def test_registry_values_come_from_real_code():
    # Red when: some single_default in the registry was quietly replaced by a literal instead of being taken from code
    # (change the real default in code and this follows — asserted with the real current value, not a guessed literal)
    from gideon.agents.base import AgentTask
    import dataclasses
    reg = DD.build_registry()
    real_tools = next(f.default for f in dataclasses.fields(AgentTask) if f.name == "tools")
    assert reg["AgentTask.tools"].single_default == real_tools


def test_claim_extraction_on_real_doc_sentences():
    # Red when: any of the value shapes (backtick / KEY=value / bare number) stops parsing, in English or Chinese phrasing
    reg = DD.build_registry()
    cases = [
        ("## Tool permissions (`AgentTask.tools`, default `none`)", "AgentTask.tools", "none"),
        ("The backlog defaults to file mode `GIDEON_BACKLOG_STORE=file`.", "GIDEON_BACKLOG_STORE", "file"),
        ("`run` accepts `--nudge-idle-min` (default 20) and `--max-rounds`.", "--nudge-idle-min", "20"),
        ("## 工具权限(`AgentTask.tools`,默认 `none`)", "AgentTask.tools", "none"),
        ("`run` 都接受 `--nudge-idle-min`(默认 20)、`--max-rounds`。", "--nudge-idle-min", "20"),
    ]
    for line, key, want in cases:
        claimed, asserts = DD.default_claim(line, reg[key], reg)
        assert asserts and claimed == want, (line, claimed)


def test_stale_default_is_flagged():
    # Red when: scan_text doesn't report stale-default when the documented value disagrees with the code
    reg = DD.build_registry()
    bad = "## Tool permissions (`AgentTask.tools`, default `write`)"
    vs = DD.scan_text("fake.md", bad, reg)
    assert len(vs) == 1 and vs[0].kind == "stale-default" and vs[0].key == "AgentTask.tools"


def test_pragma_escapes_a_stale_default_with_reason():
    # Red when: the escape hatch doesn't work, or passes without a real reason
    reg = DD.build_registry()
    bad = "## Tool permissions (`AgentTask.tools`, default `write`) <!-- docdefaults: ok(example, a deliberate counter-example) -->"
    assert DD.scan_text("fake.md", bad, reg) == []
    no_reason = "## Tool permissions (`AgentTask.tools`, default `write`) <!-- docdefaults: ok() -->"
    assert DD.scan_text("fake.md", no_reason, reg)


def test_restated_default_without_pointer_is_flagged():
    # Red when: a default is asserted, the value can't be extracted and no anchor is nearby, yet it isn't flagged "asserted a default without an anchor"
    reg = DD.build_registry()
    vs = DD.scan_text("fake.md", "`AgentTask.tools` default depends on the scenario", reg)
    assert len(vs) == 1 and vs[0].kind == "restated-default-without-pointer"


def test_restated_default_with_pointer_is_not_flagged():
    # Red when: flagged even with an anchor — the rule is too strict about "leaving an anchor"
    reg = DD.build_registry()
    vs = DD.scan_text("fake.md", "`AgentTask.tools` default depends on the scenario (see agents-usage)", reg)
    assert vs == []


def test_nearest_default_word_attributed_to_the_right_key_not_a_farther_one():
    # Red when: with several keys' own "defaults" packed in one line, a key gets a farther sentence that belongs to another key
    # (this happened for real: this module's own design note had that shape, and the "nearest attribution" rule was fixed for it)
    reg = DD.build_registry()
    line = ("`--nudge-idle-min` 默认 20、`AgentTask.tools` 默认 `none`、"
            "`GIDEON_BACKLOG_STORE` 不设时是文件模式 —— 这些句子分散在几份文档里")   # original Chinese phrasing (compat test data)
    assert DD.default_claim(line, reg["--nudge-idle-min"], reg) == ("20", True)
    assert DD.default_claim(line, reg["AgentTask.tools"], reg) == ("none", True)
    # GIDEON_BACKLOG_STORE has no "default" of its own here (only "file mode when unset", without the word default) —
    # the two nearest "defaults" are both closer to other keys; the right answer is "this line doesn't assert it", not a random pick
    assert DD.default_claim(line, reg["GIDEON_BACKLOG_STORE"], reg) == (None, False)


# ================================================================ regression lock: zero hits in the real repo docs

def test_real_docs_match_code_defaults():
    # Red when: a code default (AgentTask.tools / --nudge-idle-min / GIDEON_BACKLOG_STORE) changed without updating the
    # docs, or a doc gained a new "default X" sentence without pointing to the single source of truth
    reg = DD.build_registry()
    offenders = []
    for d in DOCS:
        text = d.read_text(encoding="utf-8")
        for v in DD.scan_text(str(d.relative_to(ROOT)), text, reg):
            offenders.append(DD.format_violation(v))
    assert not offenders, "\n".join(offenders)
