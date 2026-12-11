#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ops entry point for the Tesla containers on Ubuntu4 (1.4); called by server's cron via `bin/gideon-python`.
1.4 has no Gideon clone, so the scheduled jobs live on server and feed repo scripts to 1.4's sh over ssh:

  ops.py sync-certs   run bin/sync-certs.sh on 1.4 over ssh (overwrite and restart the container only when the NPM wildcard cert changed; NPM
                      renews it automatically before expiry and this job moves the new cert into the container daily). The repo script is authoritative, not the copy on 1.4.
  ops.py diff         compare the repo's docker-compose.yml / config.base.json / bin/sync-certs.sh with the 1.4 run directory byte for byte;
                      rc=1 on differences (acceptance: empty diff). Read-only.
Secrets (cert private key, MQTT password) stay on 1.4 and are never output by this script.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

DIR = Path(__file__).resolve().parent
REMOTE_DIR = "services/tesla-fleet-telemetry"          # relative to $HOME on 1.4
#: repo file → same relative path in the 1.4 run directory (none contain secrets)
TRACKED = ("docker-compose.yml", "config.base.json", "bin/sync-certs.sh")


def target() -> str:
    return os.environ.get("TESLA_UBUNTU4_SSH", "alex@10.0.1.4")


def ssh(args: list[str], stdin: bytes | None = None, run=subprocess.run) -> subprocess.CompletedProcess:
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", target(), *args],
               input=stdin, capture_output=True, timeout=180)


def sync_certs(run=subprocess.run) -> int:
    r = ssh(["sh", "-s"], (DIR / "bin" / "sync-certs.sh").read_bytes(), run)
    sys.stdout.write(r.stdout.decode(errors="replace"))
    if r.returncode:
        sys.stderr.write(r.stderr.decode(errors="replace")[-500:])
    return r.returncode


def diff(run=subprocess.run) -> int:
    bad = 0
    for rel in TRACKED:
        r = ssh(["cat", f"{REMOTE_DIR}/{rel}"], None, run)
        if r.returncode:
            print(f"DIFF {rel}: unreadable on 1.4 (rc={r.returncode})")
            bad = 1
        elif r.stdout != (DIR / rel).read_bytes():
            print(f"DIFF {rel}: differs from the 1.4 run directory")
            bad = 1
        else:
            print(f"same {rel}")
    return bad


def main(argv: list[str]) -> int:
    cmds = {"sync-certs": sync_certs, "diff": diff}
    if len(argv) != 1 or argv[0] not in cmds:
        print(__doc__)
        return 2
    return cmds[argv[0]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
