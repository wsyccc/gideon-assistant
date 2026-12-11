# -*- coding: utf-8 -*-
"""Credential hard gate: the source of truth for credentials is the NAS secret table (gideon.secret); new code under
src/ and services/ must not read/write credential files directly or write credentials into logs.

- Checks **added lines** of the staged diff (legacy code is inventoried in docs/design/secret-store.md and cleared over time).
- Rule: the same line has both a file IO action (open / read_text / write_text / write_private / json.dump…)
  and a credential-shaped path literal (token / .key / .pem / cookie / credential / secret / id_rsa / .netrc).
- Exempt: `secretstore.py` itself; test files; end-of-line `# credgate: ok — <reason, >= 4 chars>`.
- Right path: store with `bin/gideon secret put <name> --from-file <0600 file>`; programs use `secretstore` get-to-file
  (0600 temp copy, rebuildable with `secret refresh`) and never persist their own copy.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOTS = ("src/", "services/")
EXEMPT_FILES = {"src/gideon/secretstore.py", "src/gideon/dev/credgate.py"}
IO_RE = re.compile(r"\b(open|read_text|write_text|read_bytes|write_bytes|write_private|os\.open|json\.(dump|load)|"
                   r"shutil\.copy\w*|chmod)\s*\(")
CRED_PATH_RE = re.compile(
    r"""["'][^"'\n]*(token|\.key\b|\.pem\b|cookie|credential|secret|id_rsa|id_ed25519|\.netrc|api[_-]?key)[^"'\n]*["']""", re.I)
LOG_RE = re.compile(r"\b(print|log\w*\.\w+)\s*\(.*\b(password|api_key|\w*token|secret|cookie)\b(?!\s*[=:]\s*[\"']{2})", re.I)
OK_RE = re.compile(r"#\s*credgate:\s*ok\s*[—-]+\s*(\S.{3,})")

GUIDE = ("-> Right path: store new credentials with `bin/gideon secret put <name> --from-file <0600 file>` into the NAS gideon.secret; "
         "programs read credentials only via secretstore (get-to-file 0600 temp copy, rebuildable with secret refresh). "
         "Docs: docs/design/secret-store.md")


def line_problem(line: str) -> str:
    if OK_RE.search(line):
        return ""
    if IO_RE.search(line) and CRED_PATH_RE.search(line):
        return "reads/writes a credential file directly"
    if LOG_RE.search(line) and "secretstore" not in line:
        return "credential may end up in logs / output"
    return ""


def added_lines(root: Path) -> list[tuple[str, int, str]]:
    out = subprocess.run(["git", "-C", str(root), "diff", "--cached", "-U0", "--no-color", "--", *ROOTS],
                         capture_output=True, text=True).stdout
    rows, path, n = [], "", 0
    for ln in out.splitlines():
        if ln.startswith("+++ "):
            path = ln[6:] if ln.startswith("+++ b/") else ""
        elif ln.startswith("@@"):
            m = re.search(r"\+(\d+)", ln)
            n = int(m.group(1)) if m else 0
        elif ln.startswith("+") and path:
            rows.append((path, n, ln[1:]))
            n += 1
    return rows


def scan(rows: list[tuple[str, int, str]]) -> list[str]:
    hits = []
    for path, n, text in rows:
        base = path.rsplit("/", 1)[-1]
        if (path in EXEMPT_FILES or not path.endswith(".py") or base.startswith("test_")
                or "/tests/" in path or not path.startswith(ROOTS)):
            continue
        why = line_problem(text)
        if why:
            hits.append(f"{path}:{n} {why}:{text.strip()[:80]}")
    return hits


def problems(root: Path) -> list[str]:
    hits = scan(added_lines(root))
    if not hits:
        return []
    return ["New code touches credentials directly (hard gate: credentials live only in the NAS secret table):\n      " + "\n      ".join(hits[:8]) + "\n    " + GUIDE]
