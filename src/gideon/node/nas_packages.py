# -*- coding: utf-8 -*-
"""Runs on the Synology NAS (Python 3.8, unprivileged ai_agent user): read-only list of installed packages (`synopkg list`:
DSM's own name / version / description; no root needed). The expert capability catalog uses it to tell whether a DSM package
is installed. Takes no arguments.
"""
from __future__ import annotations

import json
import subprocess

SYNOPKG = "/usr/syno/bin/synopkg"      # not on ai_agent's PATH, so the path is hard-coded


def main():
    p = subprocess.run([SYNOPKG, "list"], capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        return {"error": f"synopkg list rc={p.returncode}: {p.stderr.strip()[:200]}"}
    return {"raw": p.stdout}


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
