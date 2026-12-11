# -*- coding: utf-8 -*-
"""Test hygiene lint: static scan for raw env edits / hard-coded write paths + direct regression locks for the socket/psql legs of the outbound seal.

Rules live in `gideon.dev.testhygiene` (pure functions, AST shape checks); each assertion states "what change turns it red".
"""
from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import pytest

from gideon.dev import testhygiene as TH

REPO = Path(__file__).resolve().parents[1]


# ================================================================ unit tests of the rules

@pytest.mark.parametrize("src", [
    'import os\ndef test_x():\n    os.environ["FOO"] = "1"\n',
    'import os\ndef test_x():\n    del os.environ["FOO"]\n',
    'import os\ndef test_x():\n    os.environ.pop("FOO", None)\n',
    'import os\ndef test_x():\n    os.putenv("FOO", "1")\n',
])
def test_raw_env_mutation_detected(src):
    # Red when: some form of raw env edit (assignment / del / pop / putenv) isn't recognized
    assert TH.raw_env_mutations(src)


@pytest.mark.parametrize("src", [
    'def test_x(monkeypatch):\n    monkeypatch.setenv("FOO", "1")\n',
    'def test_x(monkeypatch):\n    monkeypatch.delenv("FOO", raising=False)\n',
    'def test_x():\n    e = {"FOO": "1"}\n    assert e["FOO"] == "1"\n',   # not os.environ; don't flag it
])
def test_monkeypatch_is_not_flagged(src):
    # Red when: the correct form (monkeypatch) is flagged — the rule is too broad
    assert not TH.raw_env_mutations(src)


@pytest.mark.parametrize("src", [
    'def test_x():\n    open("/tmp/x.txt", "w").write("x")\n',
    'from pathlib import Path\ndef test_x():\n    Path("/tmp/x").write_text("x")\n',
    'from pathlib import Path\ndef test_x():\n    Path("/tmp/x").mkdir()\n',
    'import os\ndef test_x():\n    os.makedirs("/tmp/x")\n',
    'import os\ndef test_x():\n    os.mkdir("/tmp/x")\n',
    'import tempfile\ndef test_x():\n    tempfile.mkdtemp(dir="/tmp")\n',
    'import tempfile\ndef test_x():\n    tempfile.NamedTemporaryFile(dir="/var/tmp")\n',
])
def test_hardcoded_write_path_detected(src):
    # Red when: some real write with a literal absolute path target is missed
    assert TH.hardcoded_write_paths(src)


@pytest.mark.parametrize("src", [
    'def test_x(tmp_path):\n    (tmp_path / "x").write_text("x")\n',
    'import tempfile\ndef test_x():\n    tempfile.mkdtemp()\n',                    # no dir= given; honors TMPDIR
    'def test_x():\n    open("/etc/hosts").read()\n',                             # read-only, not a write
    # string literals testing classification: never written to disk, just command-line arguments; must not be flagged
    'def test_x():\n    hooks.bash_pre_write("s", "echo x > /tmp/y", "/repo")\n',
    'def test_x():\n    assert hooks.bash_violation("git -C /tmp/r commit -n -m x")\n',
])
def test_hardcoded_write_path_not_flagged(src):
    # Red when: tmp_path / mkdtemp without dir= / read-only / command-line literals are flagged as real filesystem writes
    assert not TH.hardcoded_write_paths(src)


@pytest.mark.parametrize("src", [
    # env={**os.environ, "HOME": ...} — PATH not pinned, so same-named host binaries get probed (the shape of a real incident)
    'import subprocess\nfrom gideon.dev import fleet as FL\n'
    'def test_x(tmp_path):\n'
    '    subprocess.run(["bash", "-c", FL.build_script("r")], env={**os.environ, "HOME": str(tmp_path)})\n',
    # Popen must be recognized too, and repo_rel passed as a keyword argument too
    'import subprocess\nfrom gideon.dev import fleet as FL\n'
    'def test_x(tmp_path):\n'
    '    subprocess.Popen([bash_abs, "-c", FL.build_script(repo_rel="r")], env={**os.environ})\n',
])
def test_build_script_env_leaks_path_detected(src):
    # Red when: a subprocess running build_script(...) with env expanding os.environ without pinning PATH is missed
    assert TH.build_script_env_leaks_path(src)


@pytest.mark.parametrize("src", [
    # correct form: PATH pinned explicitly in the same env literal
    'import subprocess\nfrom gideon.dev import fleet as FL\n'
    'def test_x(tmp_path, empty_bin):\n'
    '    subprocess.run([bash_abs, "-c", FL.build_script("r")],\n'
    '                   env={**os.environ, "HOME": str(tmp_path), "PATH": str(empty_bin)})\n',
    # other subprocesses not calling build_script(...) (e.g. git): not this lint's business; they really need the host PATH
    'import subprocess\n'
    'def test_x():\n'
    '    subprocess.run(["git", "status"], env={**os.environ, "HOME": "/x"})\n',
    # no env at all (inherits the whole host env): a separate issue; this rule only catches "tried to isolate but incompletely"; must not be flagged
    'import subprocess\nfrom gideon.dev import fleet as FL\n'
    'def test_x():\n'
    '    subprocess.run(["bash", "-c", FL.build_script("r")])\n',
])
def test_build_script_env_leaks_path_not_flagged(src):
    # Red when: PATH already pinned / not a build_script call / no env passed — none of these may be flagged
    assert not TH.build_script_env_leaks_path(src)


def test_pragma_escapes_a_real_violation_with_reason():
    # Red when: the escape hatch doesn't work (blocks legitimate code), or passes without a reason (abused as a master switch)
    src = 'import os\ndef test_x():\n    os.environ["FOO"] = "1"  # testhygiene: ok(really need a raw edit, see above)\n'
    assert TH.violations(src) == []
    no_reason = 'import os\ndef test_x():\n    os.environ["FOO"] = "1"  # testhygiene: ok()\n'
    assert TH.violations(no_reason)


def test_violations_aggregates_both_kinds_sorted_by_line():
    # Red when: not all rules are wired into violations(), or the output order is wrong
    src = (
        'import os\n'
        'def test_a():\n'
        '    open("/tmp/a", "w")\n'              # line 3
        'def test_b():\n'
        '    os.environ["X"] = "1"\n'            # line 5
    )
    vs = TH.violations(src)
    assert [v.lineno for v in vs] == [3, 5]
    assert {v.kind for v in vs} == {"hardcoded-write-path", "raw-env-mutation"}


def test_violations_includes_build_script_env_leak():
    # Red when: the build_script_env_leaks_path rule exists but isn't wired into the violations() summary
    src = ('import subprocess\nfrom gideon.dev import fleet as FL\n'
           'def test_x(tmp_path):\n'
           '    subprocess.run(["bash", "-c", FL.build_script("r")], env={**os.environ, "HOME": str(tmp_path)})\n')
    assert any(v.kind == "build-script-env-leaks-path" for v in TH.violations(src))


# ================================================================ regression lock: zero hits in the real tests/

def test_real_test_suite_has_no_hygiene_violations():
    # Red when: a new test introduces raw env edits or hard-coded write paths (the whole repo was scanned when this test was written: 0 hits)
    offenders = []
    for p in sorted(REPO.glob("tests/test_*.py")):
        if p.name == "test_test_hygiene.py":
            continue       # this file's own example snippets above are string constants, not real test code; don't self-scan
        for v in TH.violations(p.read_text(encoding="utf-8")):
            offenders.append(TH.format_violation(str(p.relative_to(REPO)), v))
    assert not offenders, "\n".join(offenders)


# ================================================================ outbound seal: socket / psql legs locked by running them for real
#
# These were only tested indirectly before (ssh via subprocess, the psql leg in test_backlog_db.py); gathered here so that
# breaking conftest.py's guarded_connect / BLOCKED_CMDS blows up in this one file.

def test_blocked_cmds_covers_the_known_outbound_binaries():
    # Red when: BLOCKED_CMDS misses any of ssh/scp/rsync/curl/wget/psql/claude/codex
    from tests.conftest import BLOCKED_CMDS
    assert {"ssh", "scp", "rsync", "curl", "wget", "psql", "claude", "codex"} <= BLOCKED_CMDS


def test_outbound_seal_blocks_raw_socket_connect():
    # Red when: conftest's guarded_connect isn't applied / is weakened, so raw sockets to non-loopback addresses aren't blocked
    # (previously this leg was only tested indirectly via ssh's subprocess; ssh goes through the Popen patch, not the socket patch — lock the two legs separately)
    from tests.conftest import OutboundBlocked
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OutboundBlocked):
            s.connect(("93.184.216.34", 80))     # fixed literal IP, no DNS; the seal must block before a real connection
    finally:
        s.close()


def test_outbound_seal_allows_loopback_socket_connect():
    # Red when: the seal blocks loopback too (locking out tests of local temp services like pg_cluster / bark_server)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        cli.connect(("127.0.0.1", port))         # must not raise OutboundBlocked
    finally:
        cli.close()
        srv.close()


def test_outbound_seal_blocks_psql_to_real_host():
    # Red when: conftest's psql leg is weakened (psql to real machines no longer blocked) — another regression lock of the same
    # rule as in test_backlog_db.py, gathered here to see all legs of the outbound seal at a glance
    from tests.conftest import OutboundBlocked
    with pytest.raises(OutboundBlocked):
        subprocess.run(["psql", "-h", "10.0.1.5", "-p", "5433", "-d", "gideon"])
