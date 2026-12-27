import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("command", ["ssh", "scp", "rsync", "curl", "psql"])
def test_services_block_outbound_commands(tmp_path, command):
    # Red if the seal falls back to tests/ or misses any command. A harmless temp program checks interception before launch.
    started = tmp_path / "started"
    executable = tmp_path / command
    executable.write_text('#!/bin/sh\n: > "$1"\n', encoding="utf-8")
    executable.chmod(0o700)

    with pytest.raises(pytest.fail.Exception, match=f"running {command} is forbidden in tests"):
        try:
            subprocess.run([executable, started], check=True)
        except Exception:
            # Production call sites may catch ordinary exceptions and degrade; a seal violation must still make pytest fail.
            pytest.fail("the outbound command was swallowed by a catch-all except")
    assert not started.exists()


def test_seal_applies_when_only_services_collected():
    # A full single-process run also loads tests/conftest.py and cannot detect a scope fallback; start a separate pytest that collects only this file's cases.
    # Seal moved back to tests/conftest.py (or anywhere covering only the tests/ subtree) → DID NOT RAISE in the subprocess → red.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_"))}
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"{Path(__file__).relative_to(REPO)}::test_services_block_outbound_commands"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0 and "5 passed" in p.stdout, p.stdout[-2000:] + p.stderr[-2000:]
