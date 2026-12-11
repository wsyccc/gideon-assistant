# -*- coding: utf-8 -*-
"""Single entry for the three gate self-hardening ratchets: logic in `src/gideon/dev/gatecheck.py`."""
from __future__ import annotations

from gideon.dev import gatecheck as GC
from .gitrepo import base_commit, commit_all, push


def test_check_passes_on_clean_repo(tmp_path):
    work = base_commit(tmp_path)
    (work / "a.py").write_text("x = 1\n")
    commit_all(work, "add")
    assert GC.check(work) == (0, "")


def test_check_stops_at_first_failing_leg(tmp_path):
    # Red when: the three legs do not short-circuit in order (e.g. the exemption ratchet is red but the rule-strength ratchet still runs and mixes messages)
    work = base_commit(tmp_path)
    (work / "a.py").write_text("x = 1\n")
    commit_all(work, "add")
    push(work)
    (work / "a.py").write_text("x = 1  # noqa: E501\n")
    commit_all(work, "sneak in a noqa")
    rc, msg = GC.check(work)
    assert rc == 5 and "noqa" in msg


def test_check_continues_past_an_approved_leg_with_informational_message(tmp_path):
    # Red when: an earlier ratchet with rc==0 but an "approved" message is treated as "stop, skip the rest" —
    # a real `bin/gideon-dev gate check` run once found the exemption ratchet's approval message short-circuiting both
    # the rule-strength and fixture-list ratchets, so neither ran
    work = base_commit(tmp_path)
    (work / "rules" / "demo").mkdir(parents=True)
    rule = ('+++\nid = "demo.sample"\ntitle = "t"\ntrigger = "global"\nenforcement = "machine"\n'
           'enforced_by = ["tests/test_sample.py"]\nsummary = "s"\n+++\nbody\n')
    (work / "rules" / "demo" / "demo.sample.md").write_text(rule)
    (work / "a.py").write_text("x = 1\n")
    commit_all(work, "init")
    push(work)

    (work / "a.py").write_text("x = 1  # noqa: E501\n")        # the exemption ratchet would block, but a trailer approves it
    (work / "rules" / "demo" / "demo.sample.md").write_text(rule.replace(
        'enforcement = "machine"', 'enforcement = "judgment"'))  # the rule-strength ratchet should block; no trailer
    commit_all(work, "add approved exemption + unapproved downgrade\n\n"
                     "Exemption: this new noqa is genuinely unavoidable, reviewed")
    rc, msg = GC.check(work)
    assert rc == 6 and "demo.sample" in msg and "approved with" in msg      # (1) approval passes, (2) the downgrade is still really blocked
