# -*- coding: utf-8 -*-
"""Read-only family member tier (design doc docs/design/family-readonly.md; registered in `config/actors.toml [[profile]]`).


People who can give commands (can_invoke) are not limited by this module; the others who pass identity checks are only those with a profile, judged by two code rules:
1. `denial`: in the executor, a capability off the tier's allowlist or not kind=read → refused with "这个要问 Alex" (ask Alex);
2. `visible_events`: from the family calendar only entries whose title concerns the child are given (Alex / Sam's medical visits, business trips etc. are not); the public calendar read path applies it.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from .config import Actor, Capability, Profile, Registry

DENY_MESSAGE = "这个要问 Alex。"


def profile_of(reg: Registry, actor: Actor) -> Profile | None:
    return None if actor.can_invoke else reg.profile(actor.profile)


def restricted(ctx) -> bool:
    """Whether this call was made by a registered person who cannot give commands (read-only tier): steps in read capabilities that "write shared data on the side" must be skipped."""
    reg = getattr(ctx, "registry", None)
    actor = reg.actor(getattr(ctx, "actor", "")) if reg is not None else None
    return actor is not None and not actor.can_invoke


def allows(ctx, cap_id: str) -> bool:
    """Ask before a read capability's handler calls another capability: the read-only tier only gets listed, enabled ones (people who can give commands are unrestricted)."""
    if not restricted(ctx):
        return True
    p = profile_of(ctx.registry, ctx.registry.actor(ctx.actor))
    cap = ctx.registry.capability(cap_id)
    return bool(p and cap and cap.enabled and cap.kind == "read" and cap_id in p.capabilities)


def denial(reg: Registry, actor: Actor, cap: Capability) -> str:
    """→ "" allow / refusal text. Someone who cannot give commands and has no tier is refused too (⛔ no default allow)."""
    if actor.can_invoke:
        return ""
    p = profile_of(reg, actor)
    if p is None or cap.kind != "read" or cap.id not in p.capabilities:
        return DENY_MESSAGE
    return ""


def _has(text: str, word: str) -> bool:
    if word.isascii():                             # English by whole word: Camp ⛔ must not match Campus
        return re.search(rf"(?i)(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])", text) is not None
    return word in text


def shows(reg: Registry, p: Profile, title: str, client: str = "") -> str:
    """Is this family calendar entry given → "named" (recognizably the child's, given whole) / "keyword" (recognized only by registered words) / "" (not given).
    client = registrant in the enrollment snapshot: if present, decide by it alone. Else look at the title: names the child → named; names an adult (someone who can give commands)
    without the child → not given; otherwise it must hit a word registered in the tier (specific class / school term)."""
    child = reg.actor(p.child)
    mine = child.aliases if child else ()
    if client:
        return "named" if any(_has(client, w) for w in mine) else ""
    if any(_has(title, w) for w in mine):
        return "named"
    if any(_has(title, w) for a in reg.actors if a.can_invoke for w in a.aliases):
        return ""
    return "keyword" if any(_has(title, w) for w in p.event_keywords) else ""


def with_last_day(e: dict) -> dict:
    """An all-day event's end is exclusive (holiday 12-16 → 01-06 = off until 01-05): add an inclusive last day for the model to read, leave end as is."""
    if not e.get("all_day") or not e.get("end"):
        return e
    last = date.fromisoformat(str(e["end"])[:10]) - timedelta(days=1)
    return {**e, "last_day_inclusive": last.isoformat()}


def visible_events(ctx, events: list[dict], cal: str = "family") -> list[dict]:
    """Read-only tier reading the family calendar → keep only what `shows` accepts (title only: the child's private matters mentioned in a description aren't given), no tier → nothing;
    entries recognized only by registered words have unstated ownership, so the description is dropped. Everything else unchanged: people who can give commands, school calendars, ctx built by scheduled jobs
    (actor is an expert name; actors entering through the executor are always registered people)."""
    if cal != "family" or not restricted(ctx):
        return events
    reg = ctx.registry
    p = profile_of(reg, reg.actor(ctx.actor))
    out = []
    for e in events:
        how = shows(reg, p, str(e.get("summary") or ""), str(e.get("client") or "")) if p else ""
        if how:
            out.append(e if how == "named" else {k: v for k, v in e.items() if k != "description"})
    return out
