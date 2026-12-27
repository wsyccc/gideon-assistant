# -*- coding: utf-8 -*-
"""Gate registry (bl-093048c1 gate slimming): config/gates.toml is the only registry of every development-side gate; the AGENTS.md gate table and
docs/generated/gates.md are generated from it; a new gate (hook event / git hook / deny-ledger gate id / block-message gate name) left unregistered is red; the deny ledger replay still blocks what should be blocked."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from gideon.dev import denyledger as DL
from gideon.dev import gates as G
from gideon.dev import hookrecovery as HR

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def reg():
    return G.load(ROOT)


def test_real_registry_reconciles(reg):
    # Red if: a new hook event / git hook / block-message gate name / ledger gate id is unregistered; a card, logic function or file the registry points to is gone
    assert G.reconcile(reg, ROOT) == []


def test_unregistered_hook_event_is_red(reg, monkeypatch):
    # Red if: a new event in hookrecovery.EVENTS (a new gate's trigger) is green unregistered; a removed event left in the registry is also green
    monkeypatch.setattr(HR, "EVENTS", HR.EVENTS + ("pre-foo",))
    assert any("pre-foo" in p for p in G.reconcile(reg, ROOT))
    monkeypatch.setattr(HR, "EVENTS", tuple(e for e in HR.EVENTS if e not in ("pre-foo", "stop")))
    assert any("stop in [events]" in p for p in G.reconcile(reg, ROOT))


def test_unregistered_githook_is_red(reg):
    # Red if: one more hook under githooks/ (say a new pre-rebase gate) is green unregistered
    hooks = dict(reg.githooks)
    hooks.pop("pre-commit")
    probs = G.reconcile(dataclasses.replace(reg, githooks=hooks), ROOT)
    assert any("githooks/pre-commit" in p for p in probs)


def test_unregistered_ledger_gate_id_is_red(reg, monkeypatch):
    # Red if: a gate newly recognized by the deny ledger (a line added to denyledger.GATES) maps to no gate and is still green
    monkeypatch.setattr(DL, "GATES", DL.GATES + (("Gideon new gate:", "new-gate", "new gate"),))
    assert any("new-gate" in p for p in G.reconcile(reg, ROOT))


def test_unregistered_refusal_head_is_red(reg, tmp_path):
    # Red if: a gate's block message ("⛔ Gideon X gate:") newly written in src/gideon/dev is green without a registry row; mentions in docstrings don't count
    d = tmp_path / "src/gideon/dev"
    d.mkdir(parents=True)
    (d / "newgate.py").write_text('"""Gideon module gate: module docstrings do not count."""\nMSG = "⛔ Gideon brand new gate: not like this"\n'
                                  'def f():\n    """Gideon function gate: function docstrings do not count either."""\n', encoding="utf-8")
    heads = G._string_heads(tmp_path)
    assert heads == {"Gideon brand new gate:": "src/gideon/dev/newgate.py"}
    # remove a gate's heads in the real repo → its block message becomes "not registered"
    gates = tuple(dataclasses.replace(g, heads=()) if g.id == "commit" else g for g in reg.gates)
    probs = G.reconcile(dataclasses.replace(reg, gates=gates), ROOT)
    assert any("Gideon commit gate:" in p and "not registered" in p for p in probs)


def test_validate_catches_stale_references(reg):
    # Red if: a card / logic function / file is deleted, a backlog id is mistyped, two gates claim one file, a trigger is unregistered, and the registry still "matches"
    g0 = reg.gates[0]
    bad = dataclasses.replace(
        g0, id="bad", card="no-such-card", triggers=("pre-nowhere",), modules=(reg.gates[1].modules[0],),
        checks=(G.Check(id="x", at="src/gideon/dev/rules.py::no_such_func", what="x", plan="bl-123"),))
    probs = G.validate(dataclasses.replace(reg, gates=reg.gates + (bad,)), ROOT)
    joined = "\n".join(probs)
    for needle in ("no-such-card", "pre-nowhere", "no_such_func", "bl-123", "belongs to both"):
        assert needle in joined, needle


def test_red_lines_stay_registered(reg):
    # Red if: slimming deletes a safety red line (--no-verify / the no-secrets-off-host credential gate / the read-back executor / test network seal / pre-push) or drops its red-line mark
    by = {g.id: g for g in reg.gates}
    for gid in ("shell", "push", "executor", "test-seal"):
        assert by[gid].red_line, gid
    assert "--no-verify is forbidden" in by["shell"].heads
    assert any(c.id == "cred" and c.red_line and not c.plan for c in by["commit"].checks)


def test_generated_outputs_in_sync(reg):
    # Red if: config/gates.toml changed without gen, the AGENTS.md gate table / docs/generated/gates.md don't match the registry (or were hand-edited)
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert G.render_agents_block(reg) in agents
    assert (ROOT / G.DOC_OUT).read_text(encoding="utf-8") == G.render_doc(reg, ROOT)
    for g in reg.gates:
        assert f"| {'🔴' if g.red_line else ''}{g.name} |" in agents


def test_stats_counts(reg):
    # Red if: gate / pending-merge counts are wrong (the before/after comparison in gates.md would be fake)
    st = G.stats(reg, ROOT)
    assert st["gates"] == len(reg.gates)
    assert st["checks"] == sum(len(g.checks) for g in reg.gates)
    assert st["pending"] == sum(1 for g in reg.gates for c in g.checks if c.plan)
    assert st["gates_after_plan"] == st["gates"] - len(G.MOVE_OUT)
    assert st["lines"] > 1000


# ---------------------------------------------------------------- replay

def _rec(gate, event, target, message, **kw):
    return {"type": "deny", "at": "2026-12-14T00:00:00+00:00", "session": "s", "gate": gate, "event": event,
            "target": target, "message": message, **kw}


def test_replay_still_denies_real_shapes(reg):
    # Red if: after slimming, something that should be blocked isn't (dead commands / main session writing code / writing repo files without the read pack) yet replay reports "still blocked";
    # or something that should be allowed now (git status) is reported as still blocked
    assert G.replay_one(reg, _rec("dead-command", "pre-bash", "git commit --no-verify -m x",
                                  "⛔ Gideon hook block: --no-verify is forbidden"))[0] == "still"
    assert G.replay_one(reg, _rec("shell-gate", "pre-bash", "git status",
                                  "⛔ Gideon hook block: shell discipline gate -- x"))[0] == "allowed"
    assert G.replay_one(reg, _rec("coord", "pre-write", "src/gideon/dev/gates.py",
                                  "⛔ Gideon main session only coordinates, no code edits"))[0] == "still"
    assert G.replay_one(reg, _rec("rules-write", "pre-write", "docs/design/gates.md",
                                  "⛔ Gideon rules write gate: before writing this file"))[0] == "still"


def test_replay_truncated_and_stateful_are_na_not_allowed(reg):
    # Red if: a truncated command prefix that can't be judged / a stateful gate is reported "allowed" (looks like slimming broke it), or a still-blocked prefix is reported n/a
    long_ok = "echo " + "a" * 200 + "…"
    assert G.replay_one(reg, _rec("shell-gate", "pre-bash", long_ok, "⛔ shell discipline gate -- x"))[0] == "n/a"
    long_bad = "git commit --no-verify -m " + "a" * 200 + "…"
    assert G.replay_one(reg, _rec("dead-command", "pre-bash", long_bad, "⛔ --no-verify is forbidden"))[0] == "still"
    assert G.replay_one(reg, _rec("bg-stop", "stop", "(end of turn)", "⛔ Gideon background work gate: headless session still has"))[0] == "n/a"
    assert G.replay_one(reg, _rec("other", "pre-bash", "x", "a completely unrecognized message"))[0] == "n/a"
    # the full field (new ledger) takes priority over the truncated target
    rec = _rec("dead-command", "pre-bash", "echo " + "a" * 150 + "…", "⛔ --no-verify is forbidden",
               full="echo " + "a" * 150 + " && git commit --no-verify -m x")
    assert G.replay_one(reg, rec)[0] == "still"


def test_load_ledger_dedups_across_copies(tmp_path):
    # Red if: one block is counted once each in the main repo / worktree / NAS copy (inflated replay numbers); filed lines and bad lines count as blocks
    rec = _rec("shell-gate", "pre-bash", "pkill -f x", "shell discipline gate")
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "s.jsonl").write_text(json.dumps(rec) + "\n{bad line\n"
                                              + json.dumps({"type": "filed", "gate": "x"}) + "\n", encoding="utf-8")
    assert len(G.load_ledger([tmp_path / "a", tmp_path / "b", tmp_path / "missing"])) == 1


def test_role_record_deny_routes_to_coord_gate(reg):
    # Red if (dev-review round 1): the ledger records "Session role records…" as domain-coord and replay by gate id goes to the expert call gate,
    # counting this kind of write ownership block under another gate
    rec = _rec("domain-coord", "pre-bash", "echo x", "⛔ Gideon coordination gate: Session role records (written only by hooks)")
    assert G._gate_of(reg, rec).id == "coord"


def test_targets_use_recorded_cwd_and_patch_headers():
    # Red if (dev-review round 1): replay pins cwd to the repo root (relative write targets in subdirs computed wrong), unrecognized write targets outside the repo count as inside,
    # a Codex patch body is parsed as shell (in-repo files changed by the patch not recognized)
    rels, unknown, is_cmd = G._targets("echo x > a.py", "pre-bash", str(ROOT / "src"))
    assert rels == ["src/a.py"] and not unknown and is_cmd
    assert G._targets("cp a \"$X\"", "pre-bash", "/tmp")[1] is False
    assert G._targets("cp a \"$X\"", "pre-bash", str(ROOT))[1] is True
    patch = "*** Begin Patch\n*** Update File: src/gideon/dev/gates.py\n@@\n-a\n+b\n*** End Patch"
    assert G._targets(patch, "codex-pre", str(ROOT)) == (["src/gideon/dev/gates.py"], False, False)


def test_load_ledger_keeps_records_differing_only_in_full(tmp_path):
    # Red if (dev-review round 1): two blocks with the same truncated prefix but different full commands are deduplicated into one
    a = _rec("shell-gate", "pre-bash", "echo …", "shell discipline gate", full="echo 1 && pkill x")
    b = dict(a, full="echo 2 && pkill y")
    (tmp_path / "s.jsonl").write_text(json.dumps(a) + "\n" + json.dumps(b) + "\n", encoding="utf-8")
    assert len(G.load_ledger([tmp_path])) == 2


def test_gen_only_replaces_gate_block_of_current_agents(tmp_path, monkeypatch):
    # Red if (dev-review round 1): gen writes back a whole earlier AGENTS.md snapshot, overwriting concurrent changes outside the gate table
    from gideon.dev import gen as GEN
    agents = tmp_path / "AGENTS.md"
    agents.write_text(f"just-edited head\n{G.GATES_START}\nstale table\n{G.GATES_END}\njust-edited tail\n", encoding="utf-8")
    want = f"old head\n{G.GATES_START}\nfresh table\n{G.GATES_END}\nold tail\n"
    monkeypatch.setattr(GEN.C, "load", lambda d: None)
    monkeypatch.setattr(GEN, "outputs", lambda reg, root: {agents: want})
    assert GEN.generate(tmp_path) == [agents]
    out = agents.read_text(encoding="utf-8")
    assert "just-edited head" in out and "just-edited tail" in out and "fresh table" in out and "stale table" not in out


def test_replay_rebases_other_worktree_and_trusts_cmd_flag(reg, tmp_path):
    # Red if (dev-review round 2): replaying another worktree's ledger from this repo treats in-repo write targets there as outside → false "allowed";
    # a file name with spaces the ledger marks "not a command" is still parsed as shell; dedup ignores cwd / event
    wt = tmp_path / "wt"
    led = wt / DL.LEDGER_DIR
    led.mkdir(parents=True)
    a = _rec("rules-write", "pre-bash", f"echo x > {wt}/src/gideon/dev/gates.py", "⛔ Gideon rules write gate: before writing this file",
             cwd=str(wt), cmd=True)
    b = dict(a, cwd=str(wt / "src"))
    (led / "s.jsonl").write_text(json.dumps(a) + "\n" + json.dumps(b) + "\n", encoding="utf-8")
    recs = G.load_ledger([led])
    assert len(recs) == 2 and recs[0]["_root"] == str(wt)
    assert G.replay_one(reg, recs[0])[0] == "still"
    assert G._targets("docs/design/a b.md", "qwen-pre", str(ROOT), is_cmd=False) == (["docs/design/a b.md"], False, False)


def test_replay_relative_ledger_patch_in_heredoc_and_fresh_session(reg, tmp_path, monkeypatch):
    # Red if (dev-review round 3): a relative --ledger records the root as "." (replay replaces every period); a patch header inside a shell command's heredoc
    # is taken as a patch (missing the real redirect target); a fixed session id that ever got receipts pollutes replay
    wt = tmp_path / "wt"
    (wt / DL.LEDGER_DIR).mkdir(parents=True)
    rec = _rec("rules-write", "pre-bash", "echo x > docs/design/gates.md", "⛔ Gideon rules write gate: before writing this file",
               cwd=str(wt), cmd=True)
    (wt / DL.LEDGER_DIR / "s.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    monkeypatch.chdir(wt)
    (r,) = G.load_ledger([Path(DL.LEDGER_DIR)])
    assert r["_root"] == str(wt)
    cmd = "cat > docs/design/gates.md <<'X'\n*** Begin Patch\n*** Update File: /tmp/elsewhere\nX"
    assert G._targets(cmd, "pre-bash", str(ROOT), is_cmd=True)[0] == ["docs/design/gates.md"]
    from gideon.dev import rules as RL
    monkeypatch.setattr(RL, "unread", lambda root, session, rels: [] if session == "gate-replay" else [("x", "")])
    assert G.replay_one(reg, _rec("rules-write", "pre-write", "docs/design/gates.md", "⛔ Gideon rules write gate: x"))[0] == "still"
