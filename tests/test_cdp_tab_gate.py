# -*- coding: utf-8 -*-
"""Machine gate: calling cdp.Page( / json/new / Target.createTarget directly under services/ src/ instead of cdp.owned_tab -> red.
cdp.py is the only implementation; a deliberate exemption ends the line with `# cdp-tab-ok: <reason>` (reason >= 4 chars)."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAT = re.compile(r"cdp\.Page\(|json/new|Target\.createTarget")
OK = re.compile(r"#\s*cdp-tab-ok:\s*\S{4,}")


def violations(files) -> list[str]:
    out = []
    for f in files:
        for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            if PAT.search(line) and not OK.search(line):
                out.append(f"{f}:{n}: {line.strip()[:80]}")
    return out


def test_no_direct_tab_opening_outside_owned_tab():
    # Red when: someone under services/ src/ opens a tab directly, bypassing owned_tab
    fs = [p for d in ("services", "src") for p in (ROOT / d).rglob("*.py")
          if p.name != "cdp.py" and not p.name.startswith("test_")]
    v = violations(fs)
    assert v == [], "open tabs only via cdp.owned_tab(port, url):\n" + "\n".join(v)


def test_gate_catches_planted_violation(tmp_path):
    # Red when: the gate regex breaks (plant 2 violations + 1 reasoned exemption; exactly 2 must be caught)
    bad = tmp_path / "x.py"
    bad.write_text("pg = cdp.Page(port)\nreq = '/json/new'\nok = cdp.Page(p)  # cdp-tab-ok: test fixture exemption\n")
    assert len(violations([bad])) == 2
