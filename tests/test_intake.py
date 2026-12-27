# -*- coding: utf-8 -*-
"""One-line request split: ownership (which domain expert) comes from catalog search (same code as
`gateway.say`, fake db); the model (fake run_agent, no real model) only picks among candidates and words
titles/acceptance criteria. Structure (kind=feature is always gideon-dev, kind=ops expert must be a
candidate, depends_on wiring when both exist) is enforced by code; an invalid model structure is rejected
as a whole.
"""
from __future__ import annotations

from datetime import datetime

import pytest

from gideon.agents.runner import AgentResult, Attempt
from gideon.dev import backlog as B
from gideon.dev import cli as DCLI
from gideon.dev import intake as IN

NOW = datetime(2026, 10, 19, 12, 0)


class FakeDb:
    """Fake DB for candidate search: ignores the terms and returns rows as-is for `candidate_experts` to
    group/sort (the real grouping lives in `gateway.say`; this only needs the right row shape)."""

    def __init__(self, rows):
        self.rows = rows

    def search(self, terms, *, limit=60, per_expert=None):
        return list(self.rows)


HA_ROW = {"id": "ha:cpu_temp", "expert": "gideon-ha", "item": "CPU temperature", "summary": "server/rusty load card",
          "status": "available", "requires": ""}


def fake_agent(data: dict) -> callable:
    def run_agent(task):
        return AgentResult(True, "claude", data=data, attempts=[Attempt("claude", "ok")])
    return run_agent


def unavailable_agent(task):
    return AgentResult(False, attempts=[Attempt("qwen", "unavailable"), Attempt("codex", "unavailable"),
                                        Attempt("claude", "rate_limited")])


# ---------------- Core split scenarios ----------------

def test_intake_splits_code_and_ops_with_dependency(tmp_path):
    # Fails if: both items are not created / kind or expert wrong / ops depends_on not wired to the feature id
    bl = B.Backlog(tmp_path)
    db = FakeDb([HA_ROW])
    agent = fake_agent({
        "needs_code": True, "needs_ops": True, "expert": "gideon-ha",
        "code_title": "Add CPU core temperature to the usage exporter",
        "code_acceptance": ["server reads coretemp", "rusty reads without sudo"],
        "ops_title": "Add CPU temperature to the HA server/rusty load card",
        "ops_acceptance": ["two new REST sensors", "one more row on the dashboard card"],
    })
    res = IN.intake("Add server and rusty CPU temperature to the HA dashboard", bl=bl, db=db, run_agent=agent, now=NOW)
    assert res.ok, res.detail
    code, ops = res.items
    assert code.kind == "feature" and code.expert == B.DEV_EXPERT and code.auto is True
    assert code.title == "Add CPU core temperature to the usage exporter" and code.acceptance == ["server reads coretemp", "rusty reads without sudo"]
    assert ops.kind == "ops" and ops.expert == "gideon-ha" and ops.auto is True
    assert ops.depends_on == [code.id]
    assert "Owned by gideon-ha" in code.notes and "gideon-dev" in code.notes
    assert code.id in ops.notes and "landed" in ops.notes
    # The persisted state matches too (not just the in-memory return value)
    assert B.Backlog(tmp_path).get(ops.id).depends_on == [code.id]
    assert res.candidates == ("gideon-ha",)


def test_intake_code_only_part_has_no_dependency(tmp_path):
    # Fails if: a code-only request also creates an empty ops item, or the feature gets a spurious depends_on
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": True, "needs_ops": False, "code_title": "Add a switch to dispatch",
                        "code_acceptance": ["tests green"]})
    res = IN.intake("Add a read-only dry-run switch to dispatch", bl=bl, db=None, run_agent=agent, now=NOW)
    assert res.ok and len(res.items) == 1
    [it] = res.items
    assert it.kind == "feature" and it.depends_on == [] and it.expert == B.DEV_EXPERT


def test_intake_ops_only_part_has_no_dependency(tmp_path):
    # Fails if: a config-only request (no Gideon code change) also gets a feature item, or ops gets a dangling dependency
    bl = B.Backlog(tmp_path)
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": False, "needs_ops": True, "expert": "gideon-ha",
                        "ops_title": "Add a toggle to the HA dashboard", "ops_acceptance": ["read-back confirms it"]})
    res = IN.intake("Add a toggle to the HA dashboard", bl=bl, db=db, run_agent=agent, now=NOW)
    assert res.ok and len(res.items) == 1
    [it] = res.items
    assert it.kind == "ops" and it.expert == "gideon-ha" and it.depends_on == []


# ---------------- Malformed JSON field shapes from the model ----------------

def test_intake_coerces_string_false_from_model_instead_of_truthy(tmp_path):
    # Fails if: the model returns the string "false" (bool("false") is True) and needs_ops is inverted into an ops item
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": True, "needs_ops": "false", "code_title": "x", "code_acceptance": []})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert res.ok and len(res.items) == 1 and res.items[0].kind == "feature"


def test_intake_rejects_unrecognized_bool_types_instead_of_guessing(tmp_path):
    # Fails if: needs_code is a number / unknown word (not a bool or a recognised true/false string) and
    # any item is created — an unclear value must reject the whole split, not be guessed as true or false
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": "unknown", "needs_ops": 1, "code_title": "x", "expert": "none"})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split" and bl.items() == []
    assert "not a recognisable boolean" in res.detail


def test_intake_coerces_non_list_acceptance_into_single_item_not_characters(tmp_path):
    # Fails if: acceptance arrives as a single string and gets stored character by character
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": True, "needs_ops": False, "code_title": "x",
                        "code_acceptance": "one whole acceptance sentence"})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert res.ok and res.items[0].acceptance == ["one whole acceptance sentence"]


# ---------------- The two writes are not one transaction ----------------

class FlakyBacklog:
    """The first `add` (code item) succeeds, the second (config item) simulates a write failure — intake
    must neither swallow the half that was really created nor pretend both succeeded. `exc` may be
    `B.BacklogError` (DB rejected) or `OSError` (local-file / outbox write failure)."""

    def __init__(self, real: B.Backlog, exc: type[Exception] = B.BacklogError, fail_at: int = 2):
        self.real, self.calls, self.exc, self.fail_at = real, 0, exc, fail_at

    def items(self):
        return self.real.items()

    def add(self, *a, **kw):
        self.calls += 1
        if self.calls == self.fail_at:
            raise self.exc("backlog write failed (simulated)")
        return self.real.add(*a, **kw)


class FlakyTransitionBacklog:
    """`add()` creates both items; the first `transition()` (flip item 1 to auto) succeeds, the second fails —
    intake must not report the flipped item as unflipped, nor omit the id already in the auto queue."""

    def __init__(self, real: B.Backlog):
        self.real, self.calls = real, 0

    def items(self):
        return self.real.items()

    def add(self, *a, **kw):
        return self.real.add(*a, **kw)

    def transition(self, item_id, verb, text=""):
        self.calls += 1
        if self.calls == 2:
            raise B.BacklogError("backlog write failed (simulated)")
        return self.real.transition(item_id, verb, text)


def test_intake_reports_which_items_were_actually_flipped_to_auto(tmp_path):
    # Fails if: per-item transition(..., "auto") is not one transaction and the report says neither item
    # was flipped although the first one already is auto=True in the DB
    real = B.Backlog(tmp_path)
    bl = FlakyTransitionBacklog(real)
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": True, "needs_ops": True, "expert": "gideon-ha",
                        "code_title": "change code", "ops_title": "change config"})
    res = IN.intake("some request", bl=bl, db=db, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "partial_write"
    [code_id] = [it.id for it in real.items() if it.title == "change code"]
    assert real.get(code_id).auto is True              # the first item really is auto already
    assert f"already flipped to auto: {code_id}" in res.detail   # precisely in the "already flipped" segment


def test_intake_reports_partial_write_instead_of_hiding_the_half_created_item(tmp_path):
    bl = FlakyBacklog(B.Backlog(tmp_path))
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": True, "needs_ops": True, "expert": "gideon-ha",
                        "code_title": "change code", "ops_title": "change config"})
    res = IN.intake("some request", bl=bl, db=db, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "partial_write"
    assert len(res.items) == 1 and res.items[0].title == "change code"      # the created half is reported as-is
    assert res.items[0].id in res.detail                                  # a human can follow up on this id
    # Fails if: the first item is already auto=True before the second exists, so a concurrent dispatch tick
    # could pick it up — the split failed (ok=False), so no half may be in the auto queue
    assert bl.real.get(res.items[0].id).auto is False


def test_intake_reports_partial_write_on_os_error_too_not_just_backlog_error(tmp_path):
    # Fails if: the second write raises OSError (local-file / outbox write, disk full / permissions) and
    # only B.BacklogError is caught — a bare traceback loses the id of the already-created item
    bl = FlakyBacklog(B.Backlog(tmp_path), exc=OSError)
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": True, "needs_ops": True, "expert": "gideon-ha",
                        "code_title": "change code", "ops_title": "change config"})
    res = IN.intake("some request", bl=bl, db=db, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "partial_write"
    assert len(res.items) == 1 and res.items[0].id in res.detail


def test_intake_reports_write_failure_on_the_first_add_too(tmp_path):
    # Fails if: the needs_code write itself fails (OSError/BacklogError) and escapes as a bare traceback
    # instead of a clear write failure; nothing was created, so no partial state is reported
    bl = FlakyBacklog(B.Backlog(tmp_path), exc=OSError, fail_at=1)
    agent = fake_agent({"needs_code": True, "needs_ops": False, "code_title": "change code"})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "partial_write" and res.items == ()


def test_intake_ops_only_write_failure_does_not_falsely_claim_code_was_built(tmp_path):
    # Fails if: with needs_code=False there is no code item, yet the error message claims one was created
    class AlwaysFailBacklog:
        def items(self):
            return []

        def add(self, *a, **kw):
            raise B.BacklogError("backlog unreachable (simulated)")
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": False, "needs_ops": True, "expert": "gideon-ha", "ops_title": "change config"})
    res = IN.intake("some request", bl=AlwaysFailBacklog(), db=db, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "partial_write" and res.items == ()
    assert "code item" not in res.detail and "already created" not in res.detail


# ---------------- Code enforces structure; invalid model output is rejected whole ----------------

def test_intake_rejects_expert_outside_candidates(tmp_path):
    # Fails if: an expert outside the candidate set is accepted (ownership is decided in code, not by the model)
    bl = B.Backlog(tmp_path)
    db = FakeDb([HA_ROW])
    agent = fake_agent({"needs_code": False, "needs_ops": True, "expert": "gideon-calendar",
                        "ops_title": "x", "ops_acceptance": []})
    res = IN.intake("some request", bl=bl, db=db, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split" and "outside the candidates" in res.detail
    assert bl.items() == []                              # nothing was written


def test_intake_rejects_when_no_candidate_available_for_ops(tmp_path):
    # Fails if: with no candidates and the model saying none, an ops item is still forced (no way to invent an expert)
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": False, "needs_ops": True, "expert": "none", "ops_title": "x"})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split"
    assert bl.items() == []


def test_intake_rejects_neither_part(tmp_path):
    # Fails if: the model says neither item is needed but a placeholder item is created anyway
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": False, "needs_ops": False})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split" and bl.items() == []


def test_intake_rejects_missing_title(tmp_path):
    # Fails if: needs_code is set without a title and an item with an empty title is created
    bl = B.Backlog(tmp_path)
    agent = fake_agent({"needs_code": True, "needs_ops": False, "code_title": "  "})
    res = IN.intake("some request", bl=bl, db=None, run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split" and bl.items() == []


def test_intake_empty_text_is_rejected_without_calling_model():
    calls = []
    IN.intake("   ", run_agent=lambda t: calls.append(t) or AgentResult(False))
    assert calls == []


def test_intake_model_unavailable_reports_and_creates_nothing(tmp_path):
    # Fails if: all three tiers fail and an item is invented anyway, or "model unavailable" is reported as "no candidates"
    bl = B.Backlog(tmp_path)
    res = IN.intake("some request", bl=bl, db=None, run_agent=unavailable_agent, now=NOW)
    assert not res.ok and res.degraded == "route_unavailable" and bl.items() == []
    assert "claude:rate_limited" in res.route_summary


def test_intake_catalog_unavailable_is_reported_separately_from_no_candidate(tmp_path):
    # Fails if: an unreachable DB (query raises) is treated as "genuinely no candidates" rather than "lookup failed"
    bl = B.Backlog(tmp_path)

    class BrokenDb:
        def search(self, *a, **k):
            raise ValueError("DB unreachable")

    agent = fake_agent({"needs_code": False, "needs_ops": True, "expert": "gideon-ha", "ops_title": "x"})
    res = IN.intake("some request", bl=bl, db=BrokenDb(), run_agent=agent, now=NOW)
    assert not res.ok and res.degraded == "invalid_split"       # no candidates -> expert not in set -> rejected
    assert "could not be queried" in res.detail and "not the same as no expert" in res.detail   # wording differs from genuinely no candidates
    assert bl.items() == []


# ---------------- Thin CLI wrapper ----------------

def test_backlog_cli_intake_wires_text_and_priority(tmp_path, monkeypatch, capsys):
    # Fails if: the CLI does not pass text/priority to intake(), ignores ok for rc, or swallows candidates/model summary
    monkeypatch.setattr(B.C, "REPO_ROOT", tmp_path)
    seen = {}

    def fake_intake(text, *, bl, priority):
        seen["text"], seen["priority"] = text, priority
        return IN.IntakeResult(True, "bl-aaaaaaaa(feature,gideon-dev):x", items=(), candidates=("gideon-ha",),
                               route_summary="claude:ok")
    monkeypatch.setattr(IN, "intake", fake_intake)
    rc = DCLI.main(["backlog", "intake", "add xxx to HA", "--priority", "P1"])
    out, err = capsys.readouterr()
    assert rc == 0 and seen == {"text": "add xxx to HA", "priority": "P1"}
    assert "bl-aaaaaaaa" in out and "gideon-ha" in err and "claude:ok" in err


def test_backlog_cli_intake_nonzero_rc_when_not_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(B.C, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(IN, "intake", lambda text, *, bl, priority: IN.IntakeResult(False, "no writable backlog split"))
    assert DCLI.main(["backlog", "intake", "a request with no context"]) == 2
