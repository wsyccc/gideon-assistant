# -*- coding: utf-8 -*-
"""Stand-in for the account pool's codex pick / report: hands out `poolcodex.Pick` in account order; each CODEX_HOME the pool "delivers" holds an auth.json.

Shape of `pick()` = `poolcodex.pick`, `report()` = `poolcodex.report`; records each pick's avoid and each reported outcome,
and cools accounts reported `limited` / `auth_failed` (mimics the pool "switching accounts on the next pick"). The real reply shape is locked in `tests/test_pool_codex.py`.
"""
from __future__ import annotations

import json
from pathlib import Path

from gideon.agents import poolcodex as PX


class FakeCodexPool:
    def __init__(self, root: Path, names=("codex", "codex_a"), tokens=("acc-1", "acc-2"), *, tier="subscription"):
        self.names, self.tier = list(names), tier
        self.homes: dict[str, Path] = {}
        for n, tok in zip(names, tokens):
            h = Path(root) / "pool-delivered" / n
            h.mkdir(parents=True, exist_ok=True)
            (h / "auth.json").write_text(json.dumps({"tokens": {"access_token": tok, "refresh_token": ""}}), encoding="utf-8")
            self.homes[n] = h
        self.picks: list[tuple[str, tuple]] = []
        self.reports: list[dict] = []
        self.cooled: set[str] = set()
        self.error: str = ""                     # non-empty = pool unreachable
        self.wait: tuple | None = None           # (until, reasons) = all full

    def pick(self, caller, *, allow_paid=True, avoid=(), machine=None):
        self.picks.append((caller, tuple(avoid)))
        if self.error:
            return PX.Pick(PX.ERROR, why=self.error)
        if self.wait is not None:
            return PX.Pick(PX.WAIT, until=self.wait[0], reasons=dict(self.wait[1]))
        for n in self.names:
            acct = f"codex:{n}"
            if acct in avoid or n in self.cooled:
                continue
            return PX.Pick(PX.CHOICE, account=acct, name=n, tier=self.tier, key_sha="",
                           env={"CODEX_HOME": str(self.homes[n]), "CODEX_API_KEY": "", "OPENAI_API_KEY": ""})
        return PX.Pick(PX.WAIT, until=None, reasons={n: "cooling / caller said not to use" for n in self.names})

    def report(self, account, outcome, *, reason="", until=None, key_sha="", **_):
        self.reports.append({"account": account, "outcome": outcome, "reason": reason, "until": until})
        if outcome in ("limited", "auth_failed"):
            self.cooled.add(account.split(":", 1)[-1])
        elif outcome == "ok":
            self.cooled.discard(account.split(":", 1)[-1])
        return True
