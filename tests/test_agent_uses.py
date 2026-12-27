# -*- coding: utf-8 -*-
"""Agent call-site registry gate. Rules live in `gideon.dev.agentuse`:
- The real repo must currently have "no problems" (a live regression lock: anyone adding an unregistered run_agent call turns this red).
- Too-short / boilerplate fields, entries pointing at missing files and stale entries are each verified separately in a fake repo.
"""
from __future__ import annotations

import pytest

from pathlib import Path

from gideon import config as C
from gideon.dev import agentuse as AU
from gideon.dev import devmode as DM
from gideon.dev import features as F

ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


CALLER = 'from gideon.agents.runner import AgentTask, run_agent\n\ndef go():\n    return run_agent(AgentTask(name="x", prompt="y"))\n'
VALID_ENTRY = '''
[[use]]
id = "{id}"
file = "{file}"
code_part = "description of the deterministic code part, over ten chars"
agent_part = "the one step given to the model, over ten chars"
why_not_code = "why this can't be written as code, over ten chars"
output_check = "how code validates the model output, over ten chars"
fallback = "what happens when everything fails, over ten chars"
label = "假功能"      # Chinese by design: the gate requires a Chinese feature name
level = "default"
'''


# ---------------------------------------------------------------- real repo state (live regression lock)

def test_real_registry_has_no_problems():
    # Red when: someone adds code calling run_agent under src/ or services/ without registering it in
    # config/agent_uses.toml (or conversely, an entry remains while the code no longer has that call site).
    assert AU.problems(ROOT) == []


#: gideon-dev's own call sites (files whose feature cards belong to no domain expert). Domain experts' files are not listed
#: here: domain sessions adding run_agent call sites must register them in the same commit, and this file belongs to
#: gideon-dev, so hard-coding them would make them unchangeable — domain files are reconciled by the registry
#: (`test_real_registry_has_no_problems`: unregistered / stale entries are red) and the per-rule locks below.
KNOWN_DEV = {
    "src/gideon/dev/review.py",
    "src/gideon/dev/structured_replay.py",   # old / new replay tool for structured output, run by hand
    "src/gideon/gateway/expertask.py",
    "src/gideon/coord/analyze.py",
    "services/feishu_bot/fixsession.py",
    "services/feishu_bot/sysagent.py",
    "services/feishu_bot/elsainv.py",
    "services/feishu_bot/familyread.py",
    "services/feishu_bot/mailcompose.py",     # send-mail-for-me, find the recipient first: parse search terms
    "services/feishu_bot/mailnew.py",         # draft / revise a new email: subject + body
    "src/gideon/idle/research.py",
    "src/gideon/idle/draft.py",
    "src/gideon/invest/extract.py",
    "src/gideon/idle/revise.py",
    "src/gideon/idle/sell.py",
    "src/gideon/idle/publishheal.py",        # why a resale publish returned CANNOT
    "services/gmail_watch/watch.py",
    "services/gmail_watch/caldiff.py",       # compare schedule-change mail with the family calendar + confirm card
    "services/feishu_bot/gapwatch.py",
    "services/feishu_bot/fallback.py",
    "services/feishu_bot/mailreply.py",
    "services/feishu_bot/modelturn.py",
    "services/feishu_bot/deepanswer.py",
    "src/gideon/plainout.py",
    "src/gideon/cli.py",
    "src/gideon/gateway/say.py",
    "src/gideon/dev/intake.py",
    "src/gideon/sessions/distill.py",
    "src/gideon/agents/high.py",
    "src/gideon/agents/consult.py",          # local-model consult
    "src/gideon/agents/ladder.py",           # escalation fallback subgraph
    "src/gideon/agents/mistakebook.py",      # weekly offline blind review of the mistake book
    "src/gideon/agents/mbquality.py",        # local person-name recognition before mistake-book export
    "src/gideon/doctor/run.py",              # correction expert: weak-signal local re-check + cloud mitigation / root cause
    "src/gideon/doctor/family.py",           # corrected answers for family members
    "src/gideon/sitelogin/intent.py",        # which source "I logged in to X" means
    "src/gideon/voice/rewrite.py",           # rewrite announcements as spoken text and pick the tone
}


def _domain_owned(files: set[str]) -> set[str]:
    """Files owned by domain experts (mode = specialist): one of the matched feature cards has a domain expert as expert."""
    cards = F.load_cards(ROOT)
    specialists = {e.id for e in C.load_experts() if e.mode == DM.SPECIALIST}
    return {f for f in files if DM.owners_of(f, cards) & specialists}


def test_real_call_sites_match_the_known_ones():
    # Red when: the scanner misses a known gideon-dev call site or counts one it shouldn't (e.g. the definition file itself);
    #          domain files' call sites aren't reconciled here (the registry does that)
    found = AU.call_sites(ROOT)
    assert found - _domain_owned(found) == KNOWN_DEV


def test_known_call_sites_do_not_hardcode_domain_files():
    # Red when: the known call sites hard-code a domain expert's file again — a domain session deleting / moving its own call
    #          site would have to edit this file (gideon-dev's, blocked by the write gate), deadlocked since call site and registration must share a commit
    assert _domain_owned(KNOWN_DEV) == set()


def test_domain_call_sites_are_found_and_registered():
    # Red when: the scanner recognizes no call site at all in domain files (nobody reconciles that half), or a domain call site isn't registered
    found = AU.call_sites(ROOT)
    domain = _domain_owned(found)
    assert domain and domain <= {u.file for u in AU.load_uses(ROOT)}


# ---------------------------------------------------------------- the detector itself

def test_call_sites_in_text_detects_direct_alias_and_attribute_forms():
    # Red when: any of direct calls / aliases / module prefixes / default-parameter injection (as in triage.py) goes
    #          unrecognized — the real repo no longer hard-codes domain files, so these forms are locked here by text
    assert AU.call_sites_in_text('from x import run_agent\nrun_agent(task)\n')
    assert AU.call_sites_in_text('run_agent_fn = None\nrun_agent_fn(task)\n')
    assert AU.call_sites_in_text('import gideon.agents.runner as AR\nAR.run_agent(task)\n')
    assert AU.call_sites_in_text('from x import run_agent\ndef process(batch, agent=run_agent):\n    return agent(batch)\n')


def test_call_sites_in_text_ignores_unrelated_calls_and_mentions():
    # Red when: an arbitrary function call, or run_agent mentioned in strings / comments, is taken as a call site
    assert not AU.call_sites_in_text('def run_agent():\n    pass\n')          # a definition isn't a call
    assert not AU.call_sites_in_text('do_other_thing(1, 2)\n')
    assert not AU.call_sites_in_text('# run_agent just a comment\nx = "run_agent just a string"\n')
    assert not AU.call_sites_in_text('this is not python (((\n')              # parse failure counts as none


# ---------------------------------------------------------------- fake repo: the registry gate's various reds

@pytest.mark.rule_fixture("workflow.code-over-prose")
def test_unregistered_call_site_is_flagged(tmp_path):
    # Deliberate violation: a new call site calls run_agent without registering in agent_uses.toml -> the registry gate must go red
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", CALLER)
    probs = AU.problems(tmp_path)
    assert any("fake_feature.py" in p and "aren't registered" in p for p in probs)


def test_registering_it_clears_the_problem(tmp_path):
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", CALLER)
    _write(tmp_path, "config/agent_uses.toml",
           VALID_ENTRY.format(id="fake-feature", file="src/gideon/connectors/fake_feature.py"))
    assert AU.problems(tmp_path) == []


def test_short_field_is_flagged_even_though_file_matches(tmp_path):
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", CALLER)
    bad = VALID_ENTRY.format(id="fake-feature", file="src/gideon/connectors/fake_feature.py").replace(
        'agent_part = "the one step given to the model, over ten chars"', 'agent_part = "short"')
    _write(tmp_path, "config/agent_uses.toml", bad)
    probs = AU.problems(tmp_path)
    assert any("agent_part" in p and "too short" in p for p in probs)


def test_stale_registration_is_flagged(tmp_path):
    # file exists but the code no longer has a call site (e.g. the feature was removed but the entry wasn't)
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", "def go():\n    return 1\n")
    _write(tmp_path, "config/agent_uses.toml",
           VALID_ENTRY.format(id="fake-feature", file="src/gideon/connectors/fake_feature.py"))
    probs = AU.problems(tmp_path)
    assert any("no longer call an agent" in p and "fake_feature.py" in p for p in probs)


def test_registration_pointing_at_missing_file_is_flagged(tmp_path):
    _write(tmp_path, "config/agent_uses.toml",
           VALID_ENTRY.format(id="ghost", file="src/gideon/connectors/does_not_exist.py"))
    probs = AU.problems(tmp_path)
    assert any("ghost" in p and "doesn't exist" in p for p in probs)


def test_duplicate_id_is_flagged_and_commit_claim_rejected(tmp_path, monkeypatch):
    # Red when: two entries (different files) reusing one id pass; when the commit gate claims by `Agent-Use: <id>`
    #          the later silently overrides the earlier and the claim actually covers another file
    from gideon.dev import commitgate as CG
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", CALLER)
    _write(tmp_path, "src/gideon/connectors/other.py", CALLER)
    _write(tmp_path, "config/agent_uses.toml",
           VALID_ENTRY.format(id="same", file="src/gideon/connectors/fake_feature.py")
           + VALID_ENTRY.format(id="same", file="src/gideon/connectors/other.py"))
    assert any("duplicate ids" in p and "same" in p for p in AU.problems(tmp_path))
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: CALLER if ref.startswith(":") else None)
    out = CG.agent_use_problems(tmp_path, [("A", "src/gideon/connectors/fake_feature.py")], "x\n\nAgent-Use: same\n")
    assert any("appears more than once" in p for p in out)


def test_duplicate_file_registration_is_flagged(tmp_path):
    entry = VALID_ENTRY.format(id="a", file="src/gideon/connectors/fake_feature.py")
    entry += VALID_ENTRY.format(id="b", file="src/gideon/connectors/fake_feature.py")
    _write(tmp_path, "src/gideon/connectors/fake_feature.py", CALLER)
    _write(tmp_path, "config/agent_uses.toml", entry)
    probs = AU.problems(tmp_path)
    assert any("is registered twice" in p for p in probs)


def test_definition_files_and_tests_are_excluded_from_call_sites(tmp_path):
    # Red when: runner's own definition file, or test files under tests/, are treated as call sites needing registration
    _write(tmp_path, "src/gideon/agents/runner.py", "def run_agent():\n    pass\n")
    _write(tmp_path, "tests/test_something.py", CALLER)
    assert AU.call_sites(tmp_path) == set()


def test_direct_bypass_file_counts_without_calling_run_agent(tmp_path):
    # known direct bypasses like alex_agent.py (no run_agent call, recognized by path) must be registered too
    _write(tmp_path, "services/android_checkin/auto_checkin/autocheckin/alex_agent.py",
           "def run_agent(app, phase):\n    return 0\n")
    found = AU.call_sites(tmp_path)
    assert "services/android_checkin/auto_checkin/autocheckin/alex_agent.py" in found
    probs = AU.problems(tmp_path)
    assert any("alex_agent.py" in p and "aren't registered" in p for p in probs)
