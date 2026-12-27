# -*- coding: utf-8 -*-
"""Automatic split of a one-line request: "add xxx to HA" becomes two items — a change to Gideon's own
code/services (`kind="feature"`, always done by `gideon-dev`) and a change to the target system's
configuration (`kind="ops"`, dispatched to the owning domain expert). The ops item depends on the feature
item (`Item.depends_on`, see `backlog.py`), so it is not dispatched until the feature has landed
(`dispatch.next_item`).

The main session should route every "add a feature" request through
`bin/gideon-dev backlog intake '<request>'` instead of deciding the split itself
(`hooks.coord_message` points here; see "main session only coordinates" in `docs/dev/agents.md`).

## Where the decisions live (code vs model; registered as `intake-split` in `config/agent_uses.toml`)

- **Ownership (which domain expert gets the work) is decided by code, not invented by the model.** The
  candidate set is the expert capability-catalog search result (`gateway.say.candidate_experts`, the same
  code as `bin/gideon say` — do not reinvent it). An `expert` outside that set counts as no choice
  (`_route`, same pattern as `say.route`). `backlog.validate` adds its own floor: the `expert` of a
  `kind=ops` item must be a `mode=specialist` domain expert in `config/experts.toml`.
- **The model does only two things:** (1) pick one candidate (or `none`) and decide whether a `kind=ops`
  item is needed; (2) decide whether a `kind=feature` item (a change to Gideon's code) is needed, and word
  each item's title and acceptance criteria.
  - `needs_ops=True` -> one `kind="ops"` item whose `expert` must be the chosen candidate (ids outside the
    candidate set are rejected).
  - `needs_code=True` -> one `kind="feature"` item; its `expert` is always `gideon-dev` (not a model choice).
  - Both -> code wires the ops item's `depends_on` to the feature item's id (code first; the ordering is
    fixed by code, not by the model).
  - The backlog notes ("owned by xxx; the code change is gideon-dev's job") are assembled by code, not
    written by the model; the model's wording is used only for titles and acceptance criteria.
- Both items go through the single filing entry `coord.filing.file` (dedupe first): a recognized existing item gets a note and is
  reused; never a new one, never changing whether it auto-dispatches.
- Model unavailable / picks outside the candidates / no title -> nothing is written to the backlog and the
  problem is reported as-is; never guess a structure. The two writes are not one transaction: if the ops
  write fails after the feature item was created (rare, e.g. a dropped DB connection), report the id that
  was created — never pretend nothing happened or that both succeeded.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from ..agents.runner import AgentResult, AgentTask, run_agent as _run_agent
from ..coord import filing
from ..gateway import say as SAY
from ..hostid import HostUnknown
from ..timeutil import home_tz
from . import backlog as B
from . import backlogdb as BD
from . import catalog as CT

#: Sentinel for "db not passed" (distinguishes explicit None = no catalog from "use the real default DB"),
#: same as `say._DEFAULT_DB`.
_DEFAULT_DB = object()


@dataclass
class IntakeResult:
    ok: bool
    detail: str
    items: tuple[B.Item, ...] = ()
    candidates: tuple[str, ...] = ()
    degraded: str = ""                 # "" / catalog_unavailable / route_unavailable / invalid_split
    route_summary: str = ""


def _prompt(text: str, now: datetime, cands: list[tuple[str, list[dict]]]) -> str:
    lines = [f"You are the request-splitting module of Gideon's development backlog. Today is {now:%Y-%m-%d}.",
             f"The owner made this one-line request: {text!r}",
             "",
             "Split it into at most two kinds of items (either may be unnecessary, but at least one must be opened):",
             "- A change to Gideon's own code/services (exporters, capabilities, crontab jobs, ...) is one "
             "kind=feature item; it is always done by gideon-dev, you do not choose who does it;",
             "- A change to the target system's own configuration (HA yaml, NAS packages, phone apps, ...) is "
             "one kind=ops item; pick its owner from the candidate experts below.",
             "",
             "Candidate domain experts from the expert capability catalog (if a kind=ops item is needed, the "
             "expert must come from this list, or answer none if none fits / no target-system config change "
             "is needed):"]
    if cands:
        for i, (expert, hits) in enumerate(cands, 1):
            shown = "; ".join(f"{it['id']}({it['item']}:{it.get('summary', '')})" for it in hits)
            lines.append(f"{i}. {expert} -- matches: {shown}")
    else:
        lines.append("(No candidates were found this time; even if a target-system config change is "
                     "needed, you may only answer none -- never invent an expert id)")
    lines += ["", "Output exactly one JSON object and nothing else:",
              '{"needs_code": true/false, "needs_ops": true/false, "expert": "<candidate id or none>", '
              '"code_title": "title of the code item (only if needs_code)", '
              '"code_acceptance": ["acceptance criterion", "..."], '
              '"ops_title": "title of the config item (only if needs_ops)", '
              '"ops_acceptance": ["acceptance criterion", "..."]}']
    return "\n".join(lines)


_TRUE_STRINGS = frozenset({"true", "yes", "y", "1"})
_FALSE_STRINGS = frozenset({"false", "no", "n", "0", "none", "null", ""})


def _parse_bool(v) -> bool | None:
    """Model JSON fields should be native bools, but sometimes arrive as strings (`"false"`/`"no"`/`"0"`);
    `bool("false")` is `True` and would invert the meaning.
    Returns `True`/`False` when recognised, `None` otherwise (never guess): numbers, lists, `None` and
    made-up words like `"unknown"` are neither "truthy unless in the false list" nor "false if unclear" —
    building backlog items from a structure the model did not state clearly is wrong; the caller (`_route`)
    treats `None` as an invalid split and rejects it."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE_STRINGS:
            return True
        if s in _FALSE_STRINGS:
            return False
    return None


def _as_str_list(v) -> list[str]:
    """List fields (acceptance criteria) sometimes arrive as a single string; iterating it would split it
    into characters. Wrap non-lists into a one-element list (empty string -> empty list); for lists, convert
    each entry to a stripped string."""
    if not isinstance(v, list):
        v = [v] if v else []
    return [str(a).strip() for a in v if str(a).strip()]


def _route(data: dict, cand_ids: frozenset[str], cand_reason: str = "") -> tuple[bool, bool, str, str]:
    """-> (needs_code, needs_ops, expert, problem). A non-empty problem means the model's structure cannot be
    written (neither item / ops picked an expert outside the candidates) — enforced in code, not by a prompt
    reminder. `cand_reason` separates "the candidate set is genuinely empty" from "no candidates could be
    looked up (DB unreachable / bad config)"; never report a DB failure as "no expert can do this"."""
    needs_code, needs_ops = _parse_bool(data.get("needs_code")), _parse_bool(data.get("needs_ops"))
    if needs_code is None or needs_ops is None:
        return False, False, "", ("needs_code/needs_ops is not a recognisable boolean "
                                  "(number/list/unknown word); cannot derive a structure")
    if not needs_code and not needs_ops:
        return False, False, "", "model says neither a code change nor a config change is needed; nothing to split"
    if not needs_ops:
        return needs_code, False, "", ""
    expert = str(data.get("expert") or "").strip()
    if expert not in cand_ids:
        if not cand_ids and cand_reason == "catalog_unavailable":
            why = ("the expert capability catalog could not be queried (DB unreachable / bad config), so the "
                   "owner cannot be confirmed; this is not the same as no expert being able to do it")
        elif expert and expert != "none":
            why = f"picked an expert outside the candidates: {expert!r}"
        else:
            why = "no suitable expert among the candidates (or the model said none)"
        return needs_code, needs_ops, "", why
    return needs_code, needs_ops, expert, ""


def intake(text: str, *, db=_DEFAULT_DB, bl: B.Backlog | None = None,
           run_agent: Callable[[AgentTask], AgentResult] = _run_agent, now: datetime | None = None,
           priority: str = "P2") -> IntakeResult:
    text = text.strip()
    if not text:
        return IntakeResult(False, "empty request, nothing to split")
    bl = bl or B.Backlog()
    now = now or datetime.now(home_tz())
    try:
        if db is _DEFAULT_DB:
            db = CT.load_db()[0]
        cands = SAY.candidate_experts(db, text) if db is not None else []
        cand_reason = "" if db is not None else "catalog_unavailable"
    except (BD.DbError, HostUnknown, tomllib.TOMLDecodeError, ValueError, TypeError, OSError):
        cands, cand_reason = [], "catalog_unavailable"
    cand_ids = frozenset(e for e, _ in cands)

    task = AgentTask(name="intake-split", prompt=_prompt(text, now, cands), expect="json",
                     required_keys=("needs_code", "needs_ops"), tools="none")
    res = run_agent(task)
    if not res.ok or not res.data:
        why = ("the expert capability catalog could not be queried" if cand_reason == "catalog_unavailable"
               else "the split model is temporarily unavailable")
        return IntakeResult(False, f"{why} ({res.summary()}); cannot split automatically -- add items manually "
                            "with `bin/gideon-dev backlog add`, or run intake again later",
                            candidates=tuple(sorted(cand_ids)),
                            degraded="route_unavailable", route_summary=res.summary())

    needs_code, needs_ops, expert, problem = _route(res.data, cand_ids, cand_reason)
    if problem:
        return IntakeResult(False, f"no writable backlog split: {problem}", candidates=tuple(sorted(cand_ids)),
                            degraded="invalid_split", route_summary=res.summary())
    code_title = str(res.data.get("code_title") or "").strip()
    ops_title = str(res.data.get("ops_title") or "").strip()
    if needs_code and not code_title:
        return IntakeResult(False, "model says a code change is needed but gave no title; no writable backlog split",
                            candidates=tuple(sorted(cand_ids)), degraded="invalid_split",
                            route_summary=res.summary())
    if needs_ops and not ops_title:
        return IntakeResult(False, "model says a config change is needed but gave no title; no writable backlog split",
                            candidates=tuple(sorted(cand_ids)), degraded="invalid_split",
                            route_summary=res.summary())
    code_acc = _as_str_list(res.data.get("code_acceptance"))
    ops_acc = _as_str_list(res.data.get("ops_acceptance"))

    date = now.strftime("%Y-%m-%d")
    items: list[B.Item] = []
    code_item: B.Item | None = None
    reused: list[str] = []      # existing items recognized by dedupe: don't create, and don't change their auto-dispatch either
    old_ids: set[str] = set()
    # Both items are created with auto=False and flipped to auto=True only after both exist. The two writes
    # are not one transaction: with auto=True at add() time, a concurrent `dispatch tick` could pick up the
    # first item while the second is still missing (or later fails), so the caller sees ok=False while
    # code_item is already running. While auto=False the queue ignores them; at flip time both are final.
    if needs_code:
        notes = f"Owner {date}: {text}. " + (f"Owned by {expert}; the code change is gideon-dev's job. "
                                             if needs_ops else "")
        try:
            others = [x.id for x in bl.items() if getattr(x, "expert", B.DEV_EXPERT) != B.DEV_EXPERT]   # code work must not merge into another expert's item
            got = filing.file(bl, code_title, kind="feature", priority=priority, expert=B.DEV_EXPERT,
                              acceptance=code_acc, notes=notes, auto=False, exclude=others)
            code_item = got.item
        except (B.BacklogError, OSError) as e:
            # OSError covers local-file mode / outbox write failures (disk full, permissions); without it the
            # caller (CLI / main session) gets a bare traceback instead of a clear write failure. Nothing has
            # been created yet, so there is no partial state to report.
            return IntakeResult(False, f"writing the code item failed: {e}", candidates=tuple(sorted(cand_ids)),
                                degraded="partial_write", route_summary=res.summary())
        items.append(code_item)
        if not got.created:
            reused.append(got.reused())
            old_ids.add(code_item.id)
    if needs_ops:
        notes = f"Owner {date}: {text}. "
        if code_item is not None:
            notes += f"Do this only after the gideon-dev item ({code_item.id}) has landed. "
        try:
            got = filing.file(bl, ops_title, kind="ops", priority=priority, expert=expert, acceptance=ops_acc,
                              notes=notes, auto=False, depends_on=[code_item.id] if code_item is not None else (),
                              exclude=[code_item.id] if code_item is not None else ())
            ops_item = got.item
        except (B.BacklogError, OSError) as e:
            # Not one transaction: when both items are needed, the code item already exists and the config
            # item failed. Report the created id so a human can add the second item or drop the first. In
            # the ops-only case there is no code item, so the message must not claim one was created.
            if code_item is not None and code_item.id in old_ids:
                msg = f"writing the config item failed: {e} (the code item is the existing {code_item.id}; none created this time)"
            elif code_item is not None:
                msg = f"writing the config item failed: {e} (but {code_item.id} was already created; decide " \
                      f"whether to add the second item manually or `backlog drop {code_item.id}`)"
            else:
                msg = f"writing the config item failed: {e}"
            return IntakeResult(False, msg, items=tuple(items), candidates=tuple(sorted(cand_ids)),
                                degraded="partial_write", route_summary=res.summary())
        items.append(ops_item)
        if not got.created:
            reused.append(got.reused())
            old_ids.add(ops_item.id)

    flipped: list[B.Item] = []
    try:
        for it in items:
            flipped.append(it if it.id in old_ids else bl.transition(it.id, "auto"))
    except (B.BacklogError, OSError) as e:
        # Per-item transitions are not one transaction. `flipped` records only the items actually flipped,
        # so the report matches the DB; the rest (the one that failed and any not yet tried) are listed
        # separately so nothing already in the auto queue gets overlooked.
        rest = items[len(flipped):]
        done_ids = ", ".join(it.id for it in flipped) or "(none)"
        rest_ids = ", ".join(it.id for it in rest)
        return IntakeResult(False, f"already flipped to auto: {done_ids}; not flipped: {rest_ids} "
                            f"(write failed: {e}) -- run `backlog auto <id>` manually for the rest",
                            items=tuple(flipped) + tuple(rest), candidates=tuple(sorted(cand_ids)),
                            degraded="partial_write", route_summary=res.summary())
    items = flipped

    detail = "; ".join([*(f"{it.id}({it.kind},{it.expert}): {it.title}" for it in items), *reused])
    return IntakeResult(True, detail, items=tuple(items), candidates=tuple(sorted(cand_ids)),
                        route_summary=res.summary())
