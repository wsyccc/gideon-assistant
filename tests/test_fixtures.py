# -*- coding: utf-8 -*-
"""Deliberate-violation fixture-list ratchet: logic in `src/gideon/dev/fixtures.py`."""
from __future__ import annotations

import pytest

from gideon.dev import fixtures as FX
from gideon.dev import rules as RL
from .gitrepo import base_commit, commit_all, git

RULE = ('+++\n'
       'id = "demo.sample"\n'
       'title = "sample rule"\n'
       'trigger = "global"\n'
       'enforcement = "machine"\n'
       'enforced_by = ["tests/test_sample.py"]\n'
       'summary = "for demonstration"\n'
       '+++\n'
       'Body.\n')

SAMPLE_TEST_WITH_FIXTURE = (
    'import pytest\n\n'
    '@pytest.mark.rule_fixture("demo.sample")\n'
    'def test_demo_violation_is_caught():\n'
    '    assert True\n'
)
SAMPLE_TEST_WITHOUT_FIXTURE = (
    'def test_demo_something_else():\n'
    '    assert True\n'
)


def _write_rule(work):
    (work / "rules" / "demo").mkdir(parents=True, exist_ok=True)
    (work / "rules" / "demo" / "demo.sample.md").write_text(RULE)


def _write_sample_test(work, text):
    (work / "tests").mkdir(exist_ok=True)
    (work / "tests" / "test_sample.py").write_text(text)


def test_fixture_ids_finds_marker(tmp_path):
    work = base_commit(tmp_path)
    _write_sample_test(work, SAMPLE_TEST_WITH_FIXTURE)
    assert FX.fixture_ids(work) == {"demo.sample"}


def test_fixture_ids_ignores_other_decorators(tmp_path):
    work = base_commit(tmp_path)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    assert FX.fixture_ids(work) == set()


def test_problems_empty_when_fixture_present(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITH_FIXTURE)
    commit_all(work, "add")
    assert FX.problems(work) == []


def test_problems_flags_missing_rule_with_no_fixture_and_no_ledger_entry(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    commit_all(work, "add")
    probs = FX.problems(work)
    assert probs and "demo.sample" in probs[0] and "has no" in probs[0]


def test_problems_passes_when_ledger_entry_hash_matches(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    commit_all(work, "add")
    rule = RL.load_rules(work)[0]
    cur = FX.enforced_hash(work, rule)
    (work / "docs" / "features").mkdir(parents=True)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text(f"demo.sample\t{cur}\n")
    assert FX.problems(work) == []


def test_problems_flags_stale_hash_when_enforced_by_code_changed(tmp_path):
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    commit_all(work, "add")
    (work / "docs" / "features").mkdir(parents=True)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text("demo.sample\tstale-hash\n")
    probs = FX.problems(work)
    assert probs and "is stale" in probs[0]


@pytest.mark.rule_fixture("gate.fixture-required")
def test_removing_the_known_violation_sample_is_caught(tmp_path):
    """Deliberate-violation fixture: deleting a rule's fixture test without adding it to the missing list -> blocked;
    registering it as missing (with the right hash) or restoring the fixture both pass."""
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITH_FIXTURE)
    commit_all(work, "add with fixture")
    assert FX.problems(work) == []          # has a fixture, clean

    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)      # fixture deleted, rule itself unchanged
    commit_all(work, "remove fixture")
    probs = FX.problems(work)
    assert probs and "demo.sample" in probs[0]

    rule = RL.load_rules(work)[0]
    cur = FX.enforced_hash(work, rule)
    (work / "docs" / "features").mkdir(parents=True)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text(f"demo.sample\t{cur}\n")
    assert FX.problems(work) == []          # registered as missing with the right hash: passes


@pytest.mark.rule_fixture("gate.fixture-required")
def test_missing_list_growth_is_blocked(tmp_path):
    """Only shrinks: the list already exists at merge-base, and the push adds entries (even with correct hashes) -> blocked."""
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    (work / "docs" / "features").mkdir(parents=True)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text("# empty\n")
    commit_all(work, "init with empty ledger")
    from .gitrepo import push
    push(work)

    rule = RL.load_rules(work)[0]
    cur = FX.enforced_hash(work, rule)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text(f"demo.sample\t{cur}\n")
    commit_all(work, "defer with correct hash")
    rc, msg = FX.check(work)
    assert rc == FX.RC_FIXTURE and "gained entries" in msg


def test_missing_list_bootstrap_commit_is_not_treated_as_growth(tmp_path):
    # Red when: the list file not existing at merge-base at all (this push lands it for the first time) is treated as
    # "grown" and blocked — a ratchet needs a starting point, which itself doesn't violate "only shrinks"
    work = base_commit(tmp_path)
    _write_rule(work)
    _write_sample_test(work, SAMPLE_TEST_WITHOUT_FIXTURE)
    commit_all(work, "init")
    from .gitrepo import push
    push(work)

    rule = RL.load_rules(work)[0]
    cur = FX.enforced_hash(work, rule)
    (work / "docs" / "features").mkdir(parents=True)
    (work / "docs" / "features" / "rule-fixtures-missing.txt").write_text(f"demo.sample\t{cur}\n")
    commit_all(work, "first time this ledger exists")
    assert FX.check(work) == (0, "")


def test_check_undecidable_without_base(tmp_path):
    work = tmp_path / "solo"
    work.mkdir()
    git(work, "init", "-q", "-b", "weird")
    (work / "a.txt").write_text("x\n")
    commit_all(work, "init")
    rc, msg = FX.check(work)
    assert rc == FX.RC_UNDECIDABLE and "undecidable" in msg
