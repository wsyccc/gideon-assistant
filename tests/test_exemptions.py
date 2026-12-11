# -*- coding: utf-8 -*-
"""Exemption ratchet: logic in `src/gideon/dev/exemptions.py`. Everything runs real git in temp repos; no network."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon.dev import exemptions as EX
from .gitrepo import base_commit, commit_all, git, push


def test_scan_rev_finds_noqa_type_ignore_and_skip_xfail(tmp_path):
    work = base_commit(tmp_path)
    (work / "a.py").write_text(
        'import os  # noqa: F401\n'
        'x: int = "1"  # type: ignore\n'
    )
    (work / "tests").mkdir()
    (work / "tests" / "test_a.py").write_text(
        'import pytest\n\n'
        '@pytest.mark.skip("demo")\n'
        'def test_x():\n'
        '    pass\n'
    )
    commit_all(work, "add")
    hits = EX.scan_rev(work, "HEAD")
    kinds = {e.kind for e in hits}
    assert kinds == {"noqa", "type-ignore", "skip-xfail"}


def test_skip_xfail_outside_tests_not_counted(tmp_path):
    # Red when: a `pytest.mark.skip` mention in a non-test file (almost certainly a false positive) is counted as an exemption
    work = base_commit(tmp_path)
    (work / "notes.py").write_text('# example: pytest.mark.skip(...) can skip a test\n')
    commit_all(work, "add")
    hits = EX.scan_rev(work, "HEAD")
    assert not any(e.kind == "skip-xfail" for e in hits)


def test_allowlist_file_non_comment_lines_count(tmp_path):
    work = base_commit(tmp_path)
    (work / "docs").mkdir()
    (work / "docs" / "features").mkdir()
    (work / "docs" / "features" / "uncovered.txt").write_text("# comment\nsrc/a.py\n\n")
    commit_all(work, "add")
    hits = EX.scan_rev(work, "HEAD")
    assert hits[EX.Exemption("docs/features/uncovered.txt", "allowlist", "src/a.py")] == 1


def test_new_exemption_is_additive_not_net(tmp_path):
    # Red when: removing one and adding another (same count) is treated as no new exemption — texts are compared, not totals
    work = base_commit(tmp_path)
    (work / "a.py").write_text('import os  # noqa: F401\n')
    commit_all(work, "add old")
    push(work)
    (work / "a.py").write_text('import sys  # noqa: F401\n')  # swapped for a different text
    commit_all(work, "swap")
    rc, msg = EX.check(work)
    assert rc == EX.RC_NEW_EXEMPTION and "import sys" in msg


@pytest.mark.rule_fixture("gate.exemption-ratchet")
def test_check_blocks_new_noqa_without_trailer(tmp_path):
    """Deliberate violation: a new `# noqa` without an approval trailer -> blocked; add the trailer -> passes."""
    work = base_commit(tmp_path)
    (work / "a.py").write_text('x = 1\n')
    commit_all(work, "init code")
    push(work)
    (work / "a.py").write_text('x = 1  # noqa: E501\n')
    commit_all(work, "add exemption without approval")
    rc, msg = EX.check(work)
    assert rc == EX.RC_NEW_EXEMPTION and "noqa" in msg

    git(work, "commit", "--amend", "-q", "-m", "add exemption\n\nException: wrong trailer name")
    rc2, _ = EX.check(work)
    assert rc2 == EX.RC_NEW_EXEMPTION       # misspelled trailer name (Exception, not Exemption) is not an approval

    git(work, "commit", "--amend", "-q", "-m", "add exemption\n\nExemption: third-party signature changed, no way around it for now")
    rc3, msg3 = EX.check(work)
    assert rc3 == 0 and "approved with" in msg3


def test_check_passes_with_no_new_exemptions(tmp_path):
    work = base_commit(tmp_path)
    (work / "a.py").write_text('x = 1  # noqa: E501\n')     # already present at merge-base
    commit_all(work, "add")
    push(work)
    (work / "b.py").write_text('y = 2\n')                     # new commit does not touch exemptions
    commit_all(work, "unrelated change")
    assert EX.check(work) == (0, "")


def test_check_undecidable_without_base(tmp_path):
    work = tmp_path / "solo"
    work.mkdir()
    git(work, "init", "-q", "-b", "weird")      # no main / origin/main
    (work / "a.py").write_text("x = 1\n")
    commit_all(work, "init")
    rc, msg = EX.check(work)
    assert rc == EX.RC_UNDECIDABLE and "undecidable" in msg
