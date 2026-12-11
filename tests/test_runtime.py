# -*- coding: utf-8 -*-
"""Runtime: every entry point goes through bin/gideon-python, with the version pinned in one place."""
from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_python_version_pinned_in_one_place():
    # Red when: .python-version and pyproject's requires-python disagree
    ver = (ROOT / ".python-version").read_text().strip()
    major_minor = ".".join(ver.split(".")[:2])
    req = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["requires-python"]
    lo = re.search(r">=\s*([\d.]+)", req).group(1)
    hi = re.search(r"<\s*([\d.]+)", req).group(1)
    assert lo == major_minor and hi.split(".")[1] == str(int(major_minor.split(".")[1]) + 1)


def test_entrypoints_go_through_gideon_python():
    # Red when: someone switches an entry point back to bare python3 (it would run 3.9 on one host)
    for f in ("bin/gideon", "bin/gideon-dev", "githooks/pre-push"):
        text = (ROOT / f).read_text()
        assert "gideon-python" in text, f
        assert not re.search(r"^\s*(exec\s+)?python3\b", text, re.M), f


def test_scheduled_commands_go_through_venv():
    services = tomllib.loads((ROOT / "config/services.toml").read_text())["service"]
    for s in services:
        if s["kind"] not in ("external", "pm2"):          # pm2 starts via ecosystem, not command
            from gideon.dev.deploy import ALLOWED_COMMANDS
            assert s["command"].startswith(ALLOWED_COMMANDS), s["id"]
            if s["command"].startswith("bash services/"):       # wrapper scripts must use gideon-python internally too
                script = ROOT / s["command"].split()[1]
                env = script.parent / "_env.sh" if (script.parent / "_env.sh").exists() else script.parent.parent / "alex" / "_env.sh"
                assert "gideon-python" in (script.read_text() + env.read_text()), s["id"]


def test_gideon_python_refuses_without_venv(tmp_path):
    # Red when: an unresolvable interpreter falls back to python3 on PATH
    fake = tmp_path / "repo"
    (fake / "bin").mkdir(parents=True)
    (fake / ".python-version").write_text("3.15.1\n")
    (fake / "bin" / "gideon-python").write_text((ROOT / "bin" / "gideon-python").read_text())
    (fake / "bin" / "gideon-python").chmod(0o755)
    p = subprocess.run([str(fake / "bin" / "gideon-python"), "-c", "print(1)"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin"})
    assert p.returncode == 3 and "gideon-venv ensure" in p.stderr


def test_running_interpreter_matches_pin():
    import sys
    ver = (ROOT / ".python-version").read_text().strip()
    assert "%d.%d" % sys.version_info[:2] == ".".join(ver.split(".")[:2]), "run with bin/gideon-python -m pytest"


def test_gideon_python_in_linked_worktree_uses_main_venv(tmp_path):
    # Red when: a git worktree created outside the repo by dispatch has no .venv -> bin/gideon-dev / hooks / pre-push all exit 3
    # (or fall back to python3 on PATH). Expected: use the main worktree's .venv; if the main worktree has none either -> exit 3 as before.
    import sys
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    main, wt = tmp_path / "main", tmp_path / "wt"
    (main / "bin").mkdir(parents=True)
    (main / ".python-version").write_text("%d.%d.0\n" % sys.version_info[:2])
    (main / "bin" / "gideon-python").write_text((ROOT / "bin" / "gideon-python").read_text())
    (main / "bin" / "gideon-python").chmod(0o755)
    for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "i"], ["worktree", "add", "-q", str(wt)]):
        subprocess.run(["git", "-C", str(main), *a], check=True, capture_output=True, env=env)
    run = lambda: subprocess.run([str(wt / "bin" / "gideon-python"), "-c", "import sys; print(sys.prefix)"],  # noqa: E731
                                 capture_output=True, text=True, env=env)
    assert run().returncode == 3                                   # main worktree has no venv either: no PATH fallback
    (main / ".venv" / "bin").mkdir(parents=True)
    (main / ".venv" / "bin" / "python").symlink_to(sys.executable)
    p = run()
    assert p.returncode == 0, p.stderr


def _fake_repo(tmp_path):
    """tmp repo: the real gideon-venv + a fake .venv/bin/python (forwards to the real interpreter but logs `-m pip`)."""
    import shutil
    (tmp_path / "bin").mkdir()
    shutil.copy(ROOT / "bin" / "gideon-venv", tmp_path / "bin" / "gideon-venv")
    ver = "{}.{}.{}".format(*sys.version_info[:3])
    (tmp_path / ".python-version").write_text(ver + "\n")
    (tmp_path / "requirements-dev.txt").write_text("a==1\n")
    (tmp_path / "requirements-runtime.txt").write_text("b==1\n")
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nif [ "$1 $2" = "-m pip" ]; then echo "$@" >> "{tmp_path}/pip.log"; exit 0; fi\n'
                  f'if [ "$1 $2" = "-m pytest" ]; then exit 0; fi\nexec {sys.executable} "$@"\n')
    py.chmod(0o755)
    return tmp_path


def test_venv_ensure_reinstalls_when_requirements_change(tmp_path):
    # Red when: ensure only checks whether imports succeed -> newly added requirements (e.g. pypdf) never get installed.
    r = _fake_repo(tmp_path)
    sh = lambda c: subprocess.run(["bash", str(r / "bin" / "gideon-venv"), c], capture_output=True, text=True)
    log = r / "pip.log"
    assert sh("check").returncode == 2 and "dependency files changed" in sh("check").stdout   # no hash = never installed
    assert sh("ensure").returncode == 0 and log.exists()                           # installed once
    n = len(log.read_text().splitlines())
    assert sh("check").returncode == 0
    assert sh("ensure").returncode == 0 and len(log.read_text().splitlines()) == n  # unchanged: skipped
    (r / "requirements-runtime.txt").write_text("b==1\npypdf==1\n")
    assert sh("check").returncode == 2
    assert sh("ensure").returncode == 0 and len(log.read_text().splitlines()) > n   # changed: reinstalled
    assert sh("check").returncode == 0
