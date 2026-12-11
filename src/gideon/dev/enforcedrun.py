# -*- coding: utf-8 -*-
"""enforced_by must run (pre-push check 4, same idea as acme `ci/enforced-checks.mjs` verify-ran):
after the full pre-push test run is green, verify that every `enforcement = machine` rule's `enforced_by` test file
was actually collected and at least one test in it passed (not conditionally skipped, not lost to a rename /
deletion). A pytest skip does not turn the run red, so rc == 0 alone cannot tell that a rule went unverified.

Reads the `--junitxml` output (pytest's default xunit2 format: `<testcase classname name>`, with a `<skipped>` child
when skipped). `classname` is a dotted module path; to recover the file path, join it as-is first, and if that file
does not exist drop the last segment and retry (tests defined inside a class).

Wiring: `bin/gideon-dev prepush` (`pushgate.prepush`) runs this step only after the full suite finished with
rc == 0; if the tests are already red the push is blocked anyway.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from . import rules as RL

RC_ENFORCED_NOT_RUN = 8


def classname_to_file(root: Path, classname: str) -> str:
    parts = [p for p in (classname or "").split(".") if p]
    for cut in (len(parts), len(parts) - 1):
        if cut <= 0:
            continue
        cand = "/".join(parts[:cut]) + ".py"
        if (root / cand).is_file():
            return cand
    return "/".join(parts) + ".py"


def parse_junit(root: Path, path: Path) -> list[dict]:
    rows: list[dict] = []
    for tc in ET.parse(path).getroot().iter("testcase"):
        classname = tc.get("classname") or ""
        rows.append({
            "file": classname_to_file(root, classname),
            "name": tc.get("name") or "",
            "skipped": tc.find("skipped") is not None,
        })
    return rows


def file_stats(rows: list[dict]) -> dict[str, dict]:
    """file -> {"total": collected count, "passed": count not skipped}."""
    out: dict[str, dict] = {}
    for r in rows:
        d = out.setdefault(r["file"], {"total": 0, "passed": 0})
        d["total"] += 1
        if not r["skipped"]:
            d["passed"] += 1
    return out


def nodeid_ran(rows: list[dict]) -> dict[str, bool]:
    """`file::function` -> did it actually run this time (not skipped)?"""
    out: dict[str, bool] = {}
    for r in rows:
        key = f"{r['file']}::{r['name']}"
        out[key] = out.get(key, False) or not r["skipped"]
    return out


def _is_test_entry(e: str) -> bool:
    """Is this `enforced_by` entry a test or code? Only tests are checked for "actually ran". `conftest.py` is
    excluded: it holds fixtures / hooks and pytest never collects it as a `<testcase>`, so rules enforced through it
    (e.g. `testing.no-outbound` via `tests/conftest.py`) can only rely on the full suite having run. (Without this
    exclusion every such rule was reported as never run against real junit output.)"""
    base = e.split("::")[0]
    if base.endswith("/conftest.py") or base == "conftest.py":
        return False
    return base.startswith("tests/") or "/test_" in base


def problems(rules: list[RL.Rule], stats: dict[str, dict], nodeids: dict[str, bool]) -> list[str]:
    out = []
    for r in rules:
        if r.enforcement != "machine":
            continue
        for e in r.enforced_by:
            if not _is_test_entry(e):
                continue
            if "::" in e:
                if not nodeids.get(e):
                    out.append(f"{r.id}: enforced_by test {e} did not actually pass this run (skipped, or not collected)")
                continue
            st = stats.get(e)
            if not st or st["passed"] == 0:
                out.append(f"{r.id}: enforced_by test file {e} had no test that actually passed this run"
                           " (skipped, or not collected)")
    return out


def render(probs: list[str]) -> str:
    lines = ["⛔ Full test suite is green, but these machine rules' enforced_by did not actually run (skipped / not collected):"]
    lines += [f"   - {p}" for p in probs]
    lines.append("   -> Find out why (skipped by a local condition? test file renamed?) and push only once truly verified")
    return "\n".join(lines)


def check(root: Path, junit_path: Path) -> tuple[int, str]:
    """-> (rc, message). Unreadable junit output -> (0, warning) (fail-open: that is missing infrastructure, and
    should not be confused with real failures like the exception ratchet / rule strength; the real pre-push always
    passes `--junitxml`, so it never takes this path). rc 8 = some machine rule's enforced_by did not actually run."""
    if not junit_path.is_file():
        return 0, f"⚠ enforced_by must-run check: {junit_path} not found, skipping verification (the real pre-push should never hit this)"
    try:
        rows = parse_junit(root, junit_path)
    except ET.ParseError as e:
        return 0, f"⚠ enforced_by must-run check: failed to parse junit output, skipping verification: {e}"
    stats = file_stats(rows)
    nodeids = nodeid_ran(rows)
    probs = problems(RL.load_rules(root), stats, nodeids)
    if not probs:
        return 0, ""
    return RC_ENFORCED_NOT_RUN, render(probs)
