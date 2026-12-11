# -*- coding: utf-8 -*-
"""Code gate: pushes to Alex have exactly one outlet, notify.owner_push.

Fails when, outside the central channel, a Bark URL / BARK_* variable / direct bark_push call / direct notify.send
call appears, or when code calling the executor's notify.owner_push does not pass a category.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "services", "bin")
SUFFIXES = {".py", ".sh", ".js", ".cjs"}
#: The central channel (the Bark outlet itself) and bark-server; evidence.py holds regexes that scan for and redact suspected secrets, it is not a client.
ALLOW = (
    "src/gideon/node/bark_push.py",
    "src/gideon/connectors/notify.py",
    "services/bark_server/",
    "services/home_network_monitor/evidence.py",
)
BARK = re.compile(r"\bBARK_[A-Z_]+|api\.day\.app|\bbark_push\b")
DIRECT_SEND = re.compile(r"\bnotify\.send\(")


def _files():
    for d in SCAN_DIRS:
        for p in sorted((ROOT / d).rglob("*")):
            rel = p.relative_to(ROOT).as_posix()
            if (p.suffix not in SUFFIXES or not p.is_file() or "node_modules" in rel or "/.venv/" in rel
                    or p.name.startswith("test_") or "/tests/" in rel or rel.startswith(ALLOW)):
                continue
            yield rel, p.read_text(encoding="utf-8", errors="ignore")


def test_no_bark_client_outside_central_channel():
    bad = [(rel, m.group(0)) for rel, text in _files() for m in [BARK.search(text)] if m]
    assert not bad, f"Bark URL / BARK_* / direct bark_push is not allowed outside the central channel (use gideon.notifyclient): {bad}"


def test_no_direct_notify_send():
    bad = [rel for rel, text in _files() if DIRECT_SEND.search(text)]
    assert not bad, f"Calling notify.send directly, bypassing the executor, is not allowed: {bad}"


CALL = re.compile(r"execute\(\s*[\"']notify\.owner_push[\"']\s*,\s*\{[^}]*\}")


def test_every_owner_push_caller_names_a_category():
    bad = [rel for rel, text in _files() for m in CALL.finditer(text) if "category" not in m.group(0)]
    assert not bad, f"Code calling the executor notify.owner_push must pass a category (config/notify.toml): {bad}"
    assert CALL.search('ex.execute("notify.owner_push", {"title": t})')   # the detector itself is not blind


def test_gate_catches_a_planted_client():
    assert BARK.search('BARK_BASE = os.getenv("BARK_BASE")') and BARK.search("https://api.day.app/x")
    assert BARK.search("from gideon.node import bark_push") and DIRECT_SEND.search("notify.send(ctx, 't', 'b')")
    assert not BARK.search("push_send category usb")
