# -*- coding: utf-8 -*-
"""Rule-strength ratchet: logic in `src/gideon/dev/rulestrength.py`."""
from __future__ import annotations

import pytest

from gideon.dev import rulestrength as RS
from .gitrepo import base_commit, commit_all, git, push

RULE = ('+++\n'
       'id = "demo.sample"\n'
       'title = "sample rule"\n'
       'trigger = "global"\n'
       'enforcement = "machine"\n'
       'enforced_by = ["tests/test_sample.py", "tests/test_sample_more.py"]\n'
       'summary = "for demonstration"\n'
       '+++\n'
       'Body.\n')


def _write_rule(work, text=RULE):
    (work / "rules" / "demo").mkdir(parents=True, exist_ok=True)
    (work / "rules" / "demo" / "demo.sample.md").write_text(text)


def test_rules_at_rev_reads_historical_tree(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    commit_all(work, "add rule")
    rules = RS.rules_at_rev(work, "HEAD")
    assert rules["demo.sample"].enforcement == "machine"
    assert rules["demo.sample"].enforced_by == ("tests/test_sample.py", "tests/test_sample_more.py")


@pytest.mark.parametrize("mutate,wants", [
    (lambda t: t.replace('enforcement = "machine"', 'enforcement = "judgment"'),
     "enforcement dropped from machine to judgment"),
    (lambda t: t.replace('enforced_by = ["tests/test_sample.py", "tests/test_sample_more.py"]',
                          'enforced_by = ["tests/test_sample.py"]'),
     "enforced_by lost"),
])
def test_problems_catches_downgrade_and_shrunk_enforced_by(tmp_path, mutate, wants):
    work = base_commit(tmp_path)
    _write_rule(work)
    commit_all(work, "add rule")
    before = RS.rules_at_rev(work, "HEAD")
    _write_rule(work, mutate(RULE))
    commit_all(work, "downgrade")
    after = RS.rules_at_rev(work, "HEAD")
    probs = RS.problems(before, after)
    assert probs and wants in probs[0]


def test_problems_catches_rule_deletion(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    commit_all(work, "add rule")
    before = RS.rules_at_rev(work, "HEAD")
    (work / "rules" / "demo" / "demo.sample.md").unlink()
    commit_all(work, "delete rule")
    after = RS.rules_at_rev(work, "HEAD")
    probs = RS.problems(before, after)
    assert probs and "was deleted" in probs[0]


@pytest.mark.rule_fixture("gate.rule-strength-ratchet")
def test_check_blocks_downgrade_without_trailer(tmp_path):
    """Deliberate-violation fixture: downgrade a machine rule to judgment without an approval trailer -> blocked; add the trailer -> passes."""
    work = base_commit(tmp_path)
    _write_rule(work)
    commit_all(work, "add rule")
    push(work)
    _write_rule(work, RULE.replace('enforcement = "machine"', 'enforcement = "judgment"'))
    commit_all(work, "quietly soften")
    rc, msg = RS.check(work)
    assert rc == RS.RC_DOWNGRADE and "demo.sample" in msg

    git(work, "commit", "--amend", "-q", "-m",
       "quietly soften\n\nRule-Downgrade: owner approved in person; this rule is temporarily downgraded")
    rc2, msg2 = RS.check(work)
    assert rc2 == 0 and "approved with" in msg2


def test_check_passes_when_only_strengthened(tmp_path):
    # Red when: adding enforced_by (stricter) is misjudged as needing approval
    work = base_commit(tmp_path)
    _write_rule(work)
    commit_all(work, "add rule")
    push(work)
    _write_rule(work, RULE.replace('enforced_by = ["tests/test_sample.py", "tests/test_sample_more.py"]',
                                   'enforced_by = ["tests/test_sample.py", "tests/test_sample_more.py", '
                                   '"tests/test_more.py"]'))
    commit_all(work, "strengthen")
    assert RS.check(work) == (0, "")


def test_check_undecidable_without_base(tmp_path):
    work = tmp_path / "solo"
    work.mkdir()
    git(work, "init", "-q", "-b", "weird")
    (work / "a.txt").write_text("x\n")
    commit_all(work, "init")
    rc, msg = RS.check(work)
    assert rc == RS.RC_UNDECIDABLE and "undecidable" in msg
