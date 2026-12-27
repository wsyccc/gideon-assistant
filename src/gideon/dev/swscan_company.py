# -*- coding: utf-8 -*-
"""swscan: with dev-harness dormant, company repos / services are not scanned or reported (split out of swscan.py, per-file budget). Doc: docs/design/swscan-dormant.md."""
from __future__ import annotations

from .. import devharnesscut

#: Company ownership (owner value in config/swscan.toml): not scanned or reported once dev-harness is dormant;
#: shared software (node / pm2 / system packages) and the hosts' own security checks are not included.
COMPANY_OWNERS = frozenset({"dev-harness", "team repo"})


def drop_company(rep: dict, cfg: dict, *, now: float | None = None) -> dict:
    """With dev-harness dormant / retired, drop company-owned Python envs and software components from the report (others unchanged). Awake = returned as is.
    Only records `company_skipped` (a count) in rep; no names, no push."""
    if not devharnesscut.is_dormant(cfg, now=now):
        return rep
    envs = [e for e in rep.get("envs", []) if e.get("owner") not in COMPANY_OWNERS]
    sw = [c for c in rep.get("software", []) if c.get("owner") not in COMPANY_OWNERS]
    skipped = len(rep.get("envs", [])) - len(envs) + len(rep.get("software", [])) - len(sw)
    return {**rep, "envs": envs, "software": sw, "company_skipped": skipped}
