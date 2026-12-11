# -*- coding: utf-8 -*-
"""No secret-shaped strings may appear in the repo (most easily brought in when merging old services: a real key was once caught in a doc that way)."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "Bark private path prefix": re.compile(r"/[0-9a-f]{32}/(push|register)"),
    "Bark device_key literal": re.compile(r'device_key"?\s*[:=]\s*"[A-Za-z0-9]{16,}"'),
    "Claude OAuth token": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "Bearer literal": re.compile(r"Bearer [A-Za-z0-9._-]{30,}"),
}


#: Exemptions with a reason each (file -> (rule, reason)). Only for things that are public anyway.
ALLOW = {
    "services/bark_server/src/apns.js": ("private key", "the official open-source Bark ships the app's APNs p8 push key publicly in its upstream repo (see services/bark_server/README.md); "
                                              "not the owner's secret; can be overridden with BARK_APNS_* env vars"),
}


def tracked_files():
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard"], capture_output=True,
                         text=True).stdout.splitlines()
    for f in out:
        p = ROOT / f
        if p.is_file() and p.stat().st_size < 2_000_000 and p.suffix not in (".png", ".jpg"):
            yield f, p


def test_no_secret_shapes_in_repo():
    hits = []
    for f, p in tracked_files():
        if f == "tests/test_no_secrets.py":
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for name, rx in PATTERNS.items():
            if rx.search(text) and ALLOW.get(f, ("",))[0] != name:
                hits.append(f"{f}: {name}")
    assert not hits, "secret-shaped strings found in the repo (move them to the runtime dir / env, keep only key names):\n" + "\n".join(hits)


def test_detector_catches_samples():
    assert PATTERNS["Bark private path prefix"].search("http://x:8080/" + "ab12" * 8 + "/push")
    assert PATTERNS["Bark device_key literal"].search('{"device_key":"' + "Ab" * 10 + '"}')
