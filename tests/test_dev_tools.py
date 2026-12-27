# -*- coding: utf-8 -*-
"""gideon-dev generated files and hooks."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import gen, hooks

ROOT = Path(__file__).resolve().parents[1]


def test_generated_files_match_registry():
    # Red when: config/*.toml changed without regenerating, or someone hand-edited .claude/agents/gideon-*.md
    assert gen.generate(ROOT, check=True) == [], "run bin/gideon-dev gen"


def test_expert_md_capability_table_points_at_feature_card():
    # Red when: the expert index pack's capability table lacks the "capability -> feature card" pointer, leaving experts no idea where usage lives
    reg = C.load(ROOT / "config")
    ha = next(e for e in reg.experts if e.id == "gideon-ha")
    md = gen.expert_md(reg, ha)
    assert "| Capability | Status | Kind | What it does | Params | Feature card |" in md
    assert "`ha.entity_state`" in md and "`connector-ha`" in md
    proposed_line = next(ln for ln in md.splitlines() if "ha.notify" in ln)
    assert proposed_line.rstrip().endswith("| — |")       # capabilities without a handler have no usage doc to point to


def test_every_expert_has_agent_file_with_frontmatter_name():
    reg = C.load(ROOT / "config")
    for e in reg.experts:
        text = (ROOT / ".claude" / "agents" / f"{e.id}.md").read_text()
        assert text.startswith(f"---\nname: {e.id}\n")


def test_gen_removes_stale_expert_files(tmp_path):
    (tmp_path / "config").mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (tmp_path / "config" / f.name).write_text(f.read_text())
    gen.generate(tmp_path)
    stale = tmp_path / ".claude" / "agents" / "gideon-old.md"
    stale.write_text("x")
    assert stale in gen.generate(tmp_path, check=True)
    gen.generate(tmp_path)
    assert not stale.exists()


def test_gen_generate_restores_root(tmp_path):
    # Red if: after generate(tmp repo root) gen._ROOT still points at the temp dir → later expert_md in the same process finds no feature cards
    # and the capability table's card column becomes all —, so tests/test_experts.py fails at random by order (hit under full xdist)
    (tmp_path / "config").mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (tmp_path / "config" / f.name).write_text(f.read_text())
    before = gen._ROOT[0]
    gen.generate(tmp_path)
    assert gen._ROOT[0] == before


@pytest.mark.parametrize("cmd", [
    "git commit --no-verify -m x",
    "git push --no-verify origin main",
    "cd repo && git commit -nm 'x'",
    "git commit -a -n -m x",
    "git push --force origin main",
    "git push -f origin HEAD:main",
])
def test_pre_bash_blocks(cmd):
    assert hooks.bash_violation(cmd)


@pytest.mark.parametrize("cmd", [
    "git commit -m 'never use --no-verify'",          # text inside quotes doesn't count
    "git push origin main",
    "git push --force origin feature/x",
    "grep -n -- --no-verify AGENTS.md",
    "git log -n 3",
])
def test_pre_bash_allows(cmd):
    assert hooks.bash_violation(cmd) == ""


def test_hook_wiring_points_at_existing_events():
    # Red when: settings.json wires an event the cli doesn't know, so the hook silently fails
    s = json.loads((ROOT / ".claude" / "settings.json").read_text())
    events = set()
    for groups in s["hooks"].values():
        for g in groups:
            for h in g["hooks"]:
                events.add(h["command"].rsplit(" ", 1)[-1])
    from gideon.dev.hooks import EVENTS  # the cli hook subcommand's choices come from this (the single list)
    assert events <= set(EVENTS)


def test_repo_git_hooks_are_installed():
    # Red when: bin/bootstrap wasn't run after clone, so pre-push is dead
    p = subprocess.run(["git", "-C", str(ROOT), "config", "core.hooksPath"], capture_output=True, text=True)
    if p.returncode not in (0, 1):
        pytest.skip("not in a git repo")
    if not p.stdout.strip() and not (Path.home() / ".config" / "gideon" / "host.toml").exists():
        pytest.skip("standalone checkout (bin/bootstrap --standalone): no host identity, so no git hooks either")
    assert p.stdout.strip() == "githooks", "run bin/bootstrap"
    assert (ROOT / "githooks" / "pre-push").stat().st_mode & 0o111
    assert (ROOT / "githooks" / "pre-commit").stat().st_mode & 0o111   # backstop of the non-dev-machine write gate


def test_session_context_states_unified_agent_order():
    # Red when: the session-start injection loses the unified order, and new sessions start claude themselves / configure separate accounts
    text = hooks.session_context()
    assert "Qwen -> Codex (auto account switch) -> agy" in text and "Claude (auto switch on rate limit" in text and "no separate accounts" in text


def test_closeout_discipline_reaches_gideon_dev_and_review_guide():
    # Red when: the shared dev discipline docs/dev/dev-discipline.md or REVIEW_GUIDE loses the three closeout rules
    #          (run it where it really runs / red + green records / the live-test field); gideon-dev's agent file stops pointing to the shared discipline
    reg = C.load(ROOT / "config")
    dev = next(e for e in reg.experts if e.id == "gideon-dev")
    md = gen.expert_md(reg, dev)
    assert gen.DEV_SECTION in md and gen.DEV_DISCIPLINE in md
    shared = (ROOT / gen.DEV_DISCIPLINE).read_text()
    rg = (ROOT / "REVIEW_GUIDE.md").read_text()
    for text in (shared, rg):
        assert "真运行的位置跑一遍" in text and "红 / 绿两条记录" in text and "实测: n/a — 理由" in text
    other = next(e for e in reg.experts if e.id == "gideon")
    assert gen.DEV_SECTION not in gen.expert_md(reg, other)


def test_review_guide_states_unified_agent_order():
    rg = (ROOT / "REVIEW_GUIDE.md").read_text()
    rule = (ROOT / "rules/safety/safety.agent-via-runner.md").read_text()
    assert "safety.agent-via-runner" in rg          # Red if: rule 8 no longer points at the rule, or the rule no longer states the unified call order (incl. agy)
    assert "Qwen → Codex → agy → Claude" in rule


def test_session_context_tells_dispatch_session_not_to_start_relay(monkeypatch):
    # Red when: dispatch-started sessions are still told to "start relay first" at session start -> they start their own relay and fight over the lock;
    # or ordinary dev sessions are no longer told to start the relay
    from gideon.dev import hooks
    from gideon.dev import relay as R
    monkeypatch.delenv(R.DISPATCH_ENV, raising=False)
    assert "relay start --nudge-idle-min" in hooks.session_context()
    monkeypatch.setenv(R.DISPATCH_ENV, "sid")
    text = hooks.session_context()
    assert "relay start --nudge-idle-min" not in text and "supervised by gideon-dev dispatch" in text


def test_session_context_has_dispatch_queue_summary(monkeypatch):
    # Red when: the session-start injection loses the dispatch queue summary / usage line; unreadable status is swallowed; the INJECT budget is exceeded
    from gideon.dev import dispatch as D
    monkeypatch.setattr(D, "status", lambda: {"running": True, "current": {"item": "bl-x", "agent": "gideon-dev"},
        "recent": [{"item": f"bl-{i}", "result": "verified", "detail": "d" * 200} for i in range(5)]})
    text = hooks.session_context()
    assert "dispatcher: running; current bl-x" in text and "recent bl-4 verified" in text and "recent bl-1 " not in text
    assert "backlog add … --auto" in text and "dispatch start --queue" in text and "dispatch status" in text
    assert "d" * 41 not in text and len(text) <= 9000
    monkeypatch.setattr(D, "status", lambda: (_ for _ in ()).throw(OSError("boom")))
    assert "dispatch status unreadable: boom" in hooks.session_context()
