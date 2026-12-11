# -*- coding: utf-8 -*-
"""enforced_by must run: logic in `src/gideon/dev/enforcedrun.py`."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon.dev import enforcedrun as EF
from gideon.dev import rules as RL

JUNIT_TMPL = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite>
{cases}
</testsuite></testsuites>
"""


def _junit(cases: str) -> str:
    return JUNIT_TMPL.format(cases=cases)


def _rule(enforced_by) -> RL.Rule:
    return RL.Rule(id="demo.sample", title="t", trigger="global", summary="s",
                  path=Path("rules/demo/demo.sample.md"), enforcement="machine",
                  enforced_by=tuple(enforced_by))


def test_classname_to_file_direct_match(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text("")
    assert EF.classname_to_file(tmp_path, "tests.test_sample") == "tests/test_sample.py"


def test_classname_to_file_strips_trailing_class(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text("")
    assert EF.classname_to_file(tmp_path, "tests.test_sample.TestFoo") == "tests/test_sample.py"


def test_parse_junit_marks_skipped(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text("")
    p = tmp_path / "out.xml"
    p.write_text(_junit(
        '<testcase classname="tests.test_sample" name="test_a"><skipped message="demo"/></testcase>'
        '<testcase classname="tests.test_sample" name="test_b"/>'
    ))
    rows = EF.parse_junit(tmp_path, p)
    by_name = {r["name"]: r["skipped"] for r in rows}
    assert by_name == {"test_a": True, "test_b": False}


def test_problems_flags_file_entirely_skipped():
    rule = _rule(["tests/test_sample.py"])
    stats = {"tests/test_sample.py": {"total": 1, "passed": 0}}
    probs = EF.problems([rule], stats, {})
    assert probs and "demo.sample" in probs[0] and "tests/test_sample.py" in probs[0]


def test_problems_flags_missing_file_entirely():
    rule = _rule(["tests/test_sample.py"])
    probs = EF.problems([rule], {}, {})
    assert probs


def test_problems_clean_when_at_least_one_passed():
    rule = _rule(["tests/test_sample.py"])
    stats = {"tests/test_sample.py": {"total": 2, "passed": 1}}
    assert EF.problems([rule], stats, {}) == []


def test_problems_checks_specific_nodeid():
    rule = _rule(["tests/test_sample.py::test_a"])
    assert EF.problems([rule], {}, {"tests/test_sample.py::test_a": True}) == []
    assert EF.problems([rule], {}, {"tests/test_sample.py::test_a": False})


def test_problems_ignores_non_test_entries():
    # Code files (not tests) are not checked for "did it run"
    rule = _rule(["src/gideon/dev/pushgate.py"])
    assert EF.problems([rule], {}, {}) == []


def test_problems_ignores_conftest_even_though_it_lives_under_tests(tmp_path):
    # Fails if: conftest.py (no test_ functions; pytest never collects it as a testcase) is treated as a test file
    # and therefore always reported as "nothing ran"
    rule = _rule(["tests/conftest.py"])
    assert EF.problems([rule], {}, {}) == []
    rule2 = _rule(["services/foo/tests/conftest.py"])
    assert EF.problems([rule2], {}, {}) == []


def test_problems_ignores_judgment_rules():
    rule = RL.Rule(id="demo.sample", title="t", trigger="global", summary="s",
                   path=Path("rules/demo/demo.sample.md"), enforcement="judgment",
                   enforced_by=("tests/test_sample.py",))
    assert EF.problems([rule], {}, {}) == []


@pytest.mark.rule_fixture("gate.enforced-must-run")
def test_check_blocks_when_enforced_test_file_skipped(tmp_path):
    """Deliberate violation sample: full suite green (rc=0) but a machine rule's enforced_by test file was entirely
    skipped -> this gate must still block."""
    root = tmp_path
    (root / "rules" / "demo").mkdir(parents=True)
    (root / "rules" / "demo" / "demo.sample.md").write_text(
        '+++\nid = "demo.sample"\ntitle = "t"\ntrigger = "global"\nenforcement = "machine"\n'
        'enforced_by = ["tests/test_sample.py"]\nsummary = "s"\n+++\nbody\n')
    (root / "tests").mkdir()
    (root / "tests" / "test_sample.py").write_text("")
    junit = root / "out.xml"
    junit.write_text(_junit(
        '<testcase classname="tests.test_sample" name="test_a"><skipped message="skipped by local condition"/></testcase>'
    ))
    rc, msg = EF.check(root, junit)
    assert rc == EF.RC_ENFORCED_NOT_RUN and "demo.sample" in msg

    junit.write_text(_junit('<testcase classname="tests.test_sample" name="test_a"/>'))
    assert EF.check(root, junit) == (0, "")


def test_check_missing_junit_file_warns_but_does_not_block(tmp_path):
    rc, msg = EF.check(tmp_path, tmp_path / "nope.xml")
    assert rc == 0 and "not found" in msg


def test_check_unparseable_junit_warns_but_does_not_block(tmp_path):
    p = tmp_path / "bad.xml"
    p.write_text("not xml at all <<<")
    rc, msg = EF.check(tmp_path, p)
    assert rc == 0 and "failed to parse" in msg
