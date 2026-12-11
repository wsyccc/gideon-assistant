# -*- coding: utf-8 -*-
"""Credential hard gate: added lines that read/write credential files directly or log credentials -> blocked; secretstore use or an end-of-line exemption with a reason -> allowed."""
from __future__ import annotations

import subprocess

from gideon.dev import credgate as CG


def test_flags_direct_credential_file_io():
    # Drop either half (IO_RE or CRED_PATH_RE) -> red
    assert CG.line_problem("tok = open('/home/u/.config/x/user-token.json').read()")
    assert CG.line_problem("Path('~/.x/app-key.pem').write_text(v)")
    assert CG.line_problem("write_private(Path.home() / 'cookie.txt', v)")


def test_flags_secret_in_log():
    # Drop LOG_RE -> red
    assert CG.line_problem("print('got', api_key)")


def test_allows_normal_and_marked_lines():
    # Too many false positives -> red: ordinary IO and reasoned exemptions pass; an exemption without a reason does not count
    assert not CG.line_problem("data = open('config/hosts.toml').read()")
    assert not CG.line_problem("print('token_count', n)")
    assert not CG.line_problem("open('x.pem')  # credgate: ok — public CA chain")
    assert CG.line_problem("open('x.pem')  # credgate: ok")


def test_scan_skips_tests_exempt_and_non_py():
    rows = [("src/gideon/a.py", 3, "open('t.token')"), ("tests/test_a.py", 1, "open('t.token')"),
            ("src/gideon/secretstore.py", 1, "open('t.token')"), ("services/x/README.md", 1, "open('t.token')"),
            ("services/x/test_y.py", 1, "open('t.token')")]
    assert [h.split(" ")[0] for h in CG.scan(rows)] == ["src/gideon/a.py:3"]


def test_added_lines_reads_staged_diff(tmp_path):
    # Reads the worktree / whole file instead of the staged diff -> red
    def g(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    g("init", "-q")
    (tmp_path / "src").mkdir()
    f = tmp_path / "src" / "a.py"
    f.write_text("x = 1\n")
    g("add", ".")
    g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i")
    f.write_text("x = 1\nopen('a.token')\n")
    assert CG.problems(tmp_path) == []          # not staged = not counted
    g("add", ".")
    got = CG.problems(tmp_path)
    assert got and "src/a.py:2" in got[0]
