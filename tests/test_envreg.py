# -*- coding: utf-8 -*-
"""Env / out-of-code config registry gate (aligned with a sibling harness's `lib/deploytodo.py`): logic only in
`src/gideon/dev/envreg.py`. Docs `docs/design/machine-gate.md`."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gideon.dev import envreg as ER

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
          "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


# ---------------------------------------------------------------- keys_in_line

@pytest.mark.parametrize("line,cands,defaulted", [
    ('x = os.environ.get("FOO_KEY")', ["FOO_KEY"], []),
    ('x = os.environ.get("FOO_KEY", "")', ["FOO_KEY"], []),                 # empty default = no usable default
    ('x = os.environ.get("FOO_KEY", "15")', ["FOO_KEY"], ["FOO_KEY"]),      # non-empty literal default = tunable
    ('x = os.getenv("FOO_KEY", "0")', ["FOO_KEY"], ["FOO_KEY"]),
    ('x = os.environ["FOO_KEY"]', ["FOO_KEY"], []),                        # subscript read, no default
    ("const X = process.env.FOO_KEY || 'abc'", ["FOO_KEY"], ["FOO_KEY"]),
    ("const X = process.env.FOO_KEY", ["FOO_KEY"], []),
    ("print('just a comment about env')", [], []),
])
def test_keys_in_line(line, cands, defaulted):
    c, d = ER.keys_in_line(line)
    assert c == cands and d == defaulted


# ---------------------------------------------------------------- path_is_scanned

@pytest.mark.parametrize("path,want", [
    ("src/gideon/node/ha_api.py", True),
    ("services/bark_server/src/server.js", True),
    ("tests/test_x.py", False),
    ("docs/design/x.md", False),
    ("knowledge/gideon-dev/x.md", False),
    ("planning/backlog/bl-1.toml", False),
    ("config/env_registry.toml", False),
    ("", False),
])
def test_path_is_scanned(path, want):
    assert ER.path_is_scanned(path) is want


# ---------------------------------------------------------------- added_lines_by_file / scan

DIFF = """diff --git a/src/gideon/node/x.py b/src/gideon/node/x.py
--- a/src/gideon/node/x.py
+++ b/src/gideon/node/x.py
@@ -1,2 +1,4 @@
 old
+key = os.environ.get("NEW_SECRET_KEY")
+tunable = os.environ.get("NEW_TUNABLE", "30")
diff --git a/tests/test_x.py b/tests/test_x.py
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,1 +1,2 @@
 old
+assert os.environ.get("NOISE_FROM_TESTS") == "1"
"""


def test_scan_finds_candidates_and_tunable_skips_test_paths():
    found = ER.scan(DIFF)
    assert found["candidates"] == ["NEW_SECRET_KEY", "NEW_TUNABLE"]     # keys under tests/ paths are not counted
    assert found["tunable"] == ["NEW_TUNABLE"]


def test_scan_ignores_common_runtime_keys():
    diff = ('diff --git a/src/gideon/x.py b/src/gideon/x.py\n+++ b/src/gideon/x.py\n'
            '+p = os.environ.get("PATH")\n+h = os.environ.get("HOME")\n')
    assert ER.scan(diff)["candidates"] == []


def test_scan_key_defaulted_in_one_spot_not_another_is_not_tunable():
    # Red when: a `_secret("K")` / empty default should force registration but slips through because a non-empty default exists elsewhere
    diff = ('diff --git a/src/gideon/a.py b/src/gideon/a.py\n+++ b/src/gideon/a.py\n'
            '+a = os.environ.get("MIXED_KEY", "x")\n'
            'diff --git a/src/gideon/b.py b/src/gideon/b.py\n+++ b/src/gideon/b.py\n'
            '+b = os.environ.get("MIXED_KEY")\n')
    found = ER.scan(diff)
    assert found["candidates"] == ["MIXED_KEY"] and found["tunable"] == []


# ---------------------------------------------------------------- registered / missing_keys

def test_registered_is_whole_word_match():
    text = 'key = "FOO"\nother = "FOOBAR"\n'
    assert ER.registered(text, "FOO") is True
    assert ER.registered(text, "FOOB") is False          # not a whole word
    assert ER.registered(text, "BAR") is False


def test_missing_keys_respects_tunable_and_allow():
    found = {"candidates": ["A", "B", "C"], "tunable": ["B"]}
    missing = ER.missing_keys(found, manifest_text='key = "A"', allow=["C"])
    assert missing == []           # A registered, B tunable, C allowed by the escape hatch


def test_skeleton_has_all_required_fields():
    s = ER.skeleton("MY_KEY")
    for field in ("key = \"MY_KEY\"", "purpose", "example", "if_unset", "manual_steps"):
        assert field in s


# ---------------------------------------------------------------- check(): real git repo + real diff

def git(r: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=r, check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a.py").write_text("x = 1\n")
    git(work, "add", "a.py")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "HEAD:main")
    return work


def test_check_passes_when_no_manifest(repo):
    (repo / "new.py").write_text('k = os.environ.get("ANY_KEY")\n')
    git(repo, "add", "new.py")
    git(repo, "commit", "-q", "-m", "add")
    rc, msg = ER.check(repo)
    assert rc == 0 and ER.MANIFEST_REL in msg


def test_check_blocks_new_unregistered_key_and_gives_skeleton(repo):
    (repo / "config").mkdir()
    (repo / ER.MANIFEST_REL).write_text("# empty\n")
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_text('k = os.environ.get("BRAND_NEW_KEY")\n')
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add new key")
    rc, msg = ER.check(repo)
    assert rc == 3 and "BRAND_NEW_KEY" in msg and "[[entry]]" in msg


def test_check_passes_once_key_registered(repo):
    (repo / "config").mkdir()
    (repo / ER.MANIFEST_REL).write_text('[[entry]]\nkey = "BRAND_NEW_KEY"\npurpose = "t"\n')
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_text('k = os.environ.get("BRAND_NEW_KEY")\n')
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add registered key")
    assert ER.check(repo) == (0, "")


def test_check_allow_escape_valve(repo):
    (repo / "config").mkdir()
    (repo / ER.MANIFEST_REL).write_text("# empty\n")
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_text('k = os.environ.get("ALLOWED_KEY")\n')
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add")
    assert ER.check(repo, allow=["ALLOWED_KEY"]) == (0, "")


def test_check_tunable_key_passes_without_registration(repo):
    (repo / "config").mkdir()
    (repo / ER.MANIFEST_REL).write_text("# empty\n")
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_text('k = os.environ.get("TUNABLE_KEY", "30")\n')
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add tunable")
    assert ER.check(repo) == (0, "")


def test_resolve_base_falls_back_to_main_when_no_origin(tmp_path):
    r = tmp_path / "solo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("x = 1\n")
    git(r, "add", "a.py")
    git(r, "commit", "-q", "-m", "init")
    assert ER.resolve_base(r) == "main"


def test_resolve_base_empty_when_nothing_resolves(tmp_path):
    r = tmp_path / "empty-repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "weird")
    assert ER.resolve_base(r) == ""


# ---------------------------------------------------------------- record_allow

def test_record_allow_appends_jsonl(tmp_path):
    ER.record_allow(tmp_path, ["A", "B"])
    import json
    line = json.loads((tmp_path / ER.ALLOW_LOG).read_text().splitlines()[0])
    assert line["keys"] == ["A", "B"] and line["ts"]
