# -*- coding: utf-8 -*-
"""Scrubbing rules of the unified message table: picked by name via the source config `scrub = [...]`; `secrets` is mandatory.

The scrubbed copy shows Elsa "what Alex can see", so only credential-like things are masked (passwords / codes / tokens / card numbers), ⛔ not order or tracking numbers, amounts or names:
those are exactly what has to be followed up (e.g. order 1000001, tracking 000000000000, $10 credit). The original stays in each source's own storage, ref points to it.
"""
from __future__ import annotations

import re
from typing import Callable

from ..agents.high import scrub_for_cloud

#: A run of "digit group + single space / dash": a card number may sit right next to other digits ("4111 1111 1111 1111 2026"), so search inside even if the whole run fails Luhn
_RUN_RE = re.compile(r"(?<![\d-])\d+(?:[ -]\d+)*")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def _mask_run(run: str) -> str:
    """In a run of digit groups find consecutive groups joining to 13–19 digits that pass Luhn (longest first, left to right) → 〔卡号〕; other groups unchanged.
    A single group (no separators) of 13–19 digits counts too; tracking / order numbers failing Luhn are left alone."""
    parts = re.split(r"([ -])", run)                 # [group, sep, group, …]
    groups, seps = parts[0::2], parts[1::2]
    out, i = [], 0
    while i < len(groups):
        hit = None
        for j in range(min(len(groups) - 1, i + 18), i - 1, -1):     # each group ≥1 digit: over 19 groups can't be one card (avoids quadratic on long digit tables)
            d = "".join(groups[i:j + 1])
            if 13 <= len(d) <= 19 and _luhn(d):
                hit = j
                break
        if hit is None:
            out.append(groups[i] + (seps[i] if i < len(seps) else ""))
            i += 1
        else:
            out.append("〔卡号〕" + (seps[hit] if hit < len(seps) else ""))
            i = hit + 1
    return "".join(out)


def cards(text: str) -> str:
    """Card numbers of 13–19 digits passing Luhn (spaces / dashes allowed, may touch other digits) → 〔卡号〕."""
    return _RUN_RE.sub(lambda m: _mask_run(m.group(0)), text)


RULES: dict[str, Callable[[str], str]] = {
    "secrets": scrub_for_cloud,      # labelled passwords / codes / tokens / Cookie / private keys / Bearer / sk- / long hex (agents/high.py)
    "cards": cards,
}
REQUIRED = ("secrets",)


def apply(rules, text: str) -> str:
    out = str(text or "")
    for r in rules:
        out = RULES[r](out)
    return out
