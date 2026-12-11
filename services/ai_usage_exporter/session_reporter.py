#!/usr/bin/env python3
"""Report live Claude processes and recent transcript activity to the exporter."""

import glob
import json
import os
import re
import socket
import subprocess
import time
import urllib.request


COLLECTOR = os.getenv("CLAUDE_SESSION_COLLECTOR", "http://10.0.1.6:8765/sessions")
TOKEN = os.getenv("CLAUDE_PUSH_TOKEN", "")
INTERVAL = max(5.0, float(os.getenv("CLAUDE_SESSION_REPORT_SECONDS", "10")))


def sessions():
    result = []
    pids = subprocess.run(
        ["pgrep", "-x", "claude"], capture_output=True, text=True
    ).stdout.split()
    for pid in pids:
        command = subprocess.run(
            ["ps", "-p", pid, "-o", "command="], capture_output=True, text=True
        ).stdout
        match = re.search(r"(?:--session-id|--resume)(?:=|\s+)([0-9a-f-]{36})", command)
        if not match:
            continue
        session_id = match.group(1)
        for account, dirname in (("claude", ".claude"), ("claude_all", ".claude_all")):
            pattern = os.path.expanduser(f"~/{dirname}/projects/**/{session_id}.jsonl")
            paths = glob.glob(pattern, recursive=True)
            if paths:
                result.append({
                    "account": account,
                    "session_id": session_id,
                    "last_activity_epoch": max(os.path.getmtime(path) for path in paths),
                })
                break
    return result


def report():
    body = json.dumps({"host": socket.gethostname(), "sessions": sessions()}).encode()
    request = urllib.request.Request(
        COLLECTOR,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
    )
    urllib.request.urlopen(request, timeout=5).read()


if not TOKEN:
    raise SystemExit("CLAUDE_PUSH_TOKEN is required")

while True:
    try:
        report()
    except Exception:
        pass
    time.sleep(INTERVAL)
