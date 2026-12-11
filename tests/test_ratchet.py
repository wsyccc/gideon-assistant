# -*- coding: utf-8 -*-
"""Shared read-only git helpers for the three gate self-hardening ratchets; logic in `src/gideon/dev/ratchet.py`."""
from __future__ import annotations

import pytest

from gideon.dev import ratchet as RT
from .gitrepo import base_commit, commit_all, git


def test_show_returns_none_for_missing_file(tmp_path):
    work = base_commit(tmp_path)
    assert RT.show(work, "HEAD", "nope.txt") is None
    assert RT.show(work, "HEAD", "README.md") == "placeholder"      # default_git strips output by convention


def test_ls_tree_empty_for_missing_pathspec(tmp_path):
    work = base_commit(tmp_path)
    assert RT.ls_tree(work, "HEAD", "rules") == []


def test_grep_finds_matches_with_lineno_and_content(tmp_path):
    work = base_commit(tmp_path)
    (work / "a.py").write_text("x = 1\nimport os  # noqa: F401\n")
    commit_all(work, "add")
    rows = RT.grep(work, "HEAD", r"#\s*noqa\b", ("*.py",))
    assert rows == [("a.py", 2, "import os  # noqa: F401")]


def test_grep_no_match_is_empty_not_error(tmp_path):
    work = base_commit(tmp_path)
    assert RT.grep(work, "HEAD", "ZZZNOPE_WONT_MATCH", ("*.py",)) == []


def test_grep_infra_error_raises(tmp_path):
    work = base_commit(tmp_path)
    with pytest.raises(RT.RatchetError):
        RT.grep(work, "not-a-real-rev", "x", ("*.py",))


def test_commit_messages_concatenates_range(tmp_path):
    work = base_commit(tmp_path)
    base = git(work, "rev-parse", "HEAD")
    (work / "a.py").write_text("x = 1\n")
    commit_all(work, "first\n\nExemption: the first reason")
    (work / "b.py").write_text("y = 2\n")
    commit_all(work, "second")
    text = RT.commit_messages(work, base, "HEAD")
    assert "Exemption: the first reason" in text and "second" in text


def test_trailer_requires_min_length_and_exact_key():
    msg = "changed something\n\nExemption: nope\n"
    assert RT.trailer(msg, "Exemption") == ""        # "nope" is under 6 chars
    msg2 = "changed something\n\nExemption: third-party signature changed, unavoidable\n"
    assert RT.trailer(msg2, "Exemption") == "third-party signature changed, unavoidable"
    assert RT.trailer(msg2, "Rule-Downgrade") == ""   # wrong key name does not count


def test_sha256_concat_is_order_and_boundary_sensitive():
    assert RT.sha256_concat(["a", "b"]) != RT.sha256_concat(["ab"])
    assert RT.sha256_concat(["a", "b"]) != RT.sha256_concat(["b", "a"])
    assert RT.sha256_concat(["a", "b"]) == RT.sha256_concat(["a", "b"])
