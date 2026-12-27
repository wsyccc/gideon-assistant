# -*- coding: utf-8 -*-
"""Backlog, knowledge cards, commit gate (commitgate), mutation probe (mutate)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from gideon.dev import backlog as B
from gideon.dev import commitgate as G
from gideon.dev import features as F
from gideon.dev import knowledge as K
from gideon.dev import mutate as M

ROOT = Path(__file__).resolve().parents[1]


# ---------- backlog ----------

def test_repo_backlog_and_knowledge_valid():
    # Fails if: someone hand-edits the backlog / breaks a knowledge card's format
    B.Backlog(ROOT).items()
    K.load(ROOT)


def test_backlog_lifecycle(tmp_path):
    bl = B.Backlog(tmp_path)
    it = bl.add("ChargePoint move-car reminder", priority="P1", expert="gideon-ha", acceptance=["push 3 hours before charging completes"])
    assert (tmp_path / B.DIR / f"{it.id}.toml").exists()
    bl.transition(it.id, "start")
    with pytest.raises(B.BacklogError, match="evidence"):
        bl.transition(it.id, "done")                                    # fails if done is allowed without evidence
    done = bl.transition(it.id[:6], "done", "tests/test_x.py;实测:ran on server, push reached the phone")
    assert done.status == "done" and len(done.log) == 3
    assert bl.get(it.id).evidence.startswith("tests/")
    with pytest.raises(B.BacklogError):
        bl.transition(it.id, "start")                                   # a done item must be reopened first


def test_backlog_done_requires_qualified_live_test(tmp_path):
    # Fails if: done skips the "实测:" (live test) segment / accepts the bare word (so "未实测", "not live-tested",
    #           passes) / accepts an empty segment or n/a without a reason / status changes to done after a
    #           rejection / valid forms (full-width colon, n/a with reason, segment in the middle) are rejected.
    # "实测:" is the Chinese evidence marker parsed by backlog.LIVE_TEST_RE.
    bl = B.Backlog(tmp_path)
    it = bl.add("x")
    for bad, why in (("tests/test_x.py green", "lacks a"), ("unit tests green, 未实测", "lacks a"),
                     ("tests green;实测:", "too thin"), ("tests green;实测: ran;commit abc1234", "too thin"),
                     ("实测: n/a", "n/a"), ("实测: N/A — lazy", "n/a")):
        with pytest.raises(B.BacklogError, match=why):
            bl.transition(it.id, "done", bad)
        assert bl.get(it.id).status == "open" and bl.get(it.id).evidence == ""
    for good in ("abc123;实测:on server bin/gideon run ha.presence read back home", "实测：real dispatch in a sandbox bare repo verified",
                 "实测: n/a — docs-only change, nothing to run", "实测: n/a;实测:ran dispatch next on the MacBook"):
        assert B.live_test_problem(good) == "", good
    assert B.live_test_problem("实测: nas host, ran it there") == ""  # "nas" is not n/a
    bl.transition(it.id, "done", "实测: n/a — docs-only change, nothing to run")
    assert bl.get(it.id).status == "done"
    f = tmp_path / B.DIR / f"{it.id}.toml"                          # old items without a live-test segment still load (not validated)
    f.write_text(f.read_text().replace("实测: n/a — docs-only change, nothing to run", "old evidence"))
    assert bl.get(it.id).evidence == "old evidence"


def test_backlog_recast_changes_kind_and_expert_only(tmp_path):
    # Fails if: recast does not change kind/expert (wrong values cannot be fixed) / changes other fields (status,
    # evidence) / accepts a no-op (silently logging an empty entry)
    bl = B.Backlog(tmp_path)
    it = bl.add("check a timezone issue", expert="gideon-ha", auto=True)
    assert it.kind == "feature"
    got = bl.recast(it.id, kind="ops", expert="gideon-calendar")
    assert got.kind == "ops" and got.expert == "gideon-calendar" and got.status == "open" and got.auto is True
    assert "kind=ops" in got.log[-1]["text"] and "expert=gideon-calendar" in got.log[-1]["text"]
    with pytest.raises(B.BacklogError, match="recast"):
        bl.recast(it.id)                                          # nothing changed, no reason to log an entry
    with pytest.raises(B.BacklogError, match="kind"):
        bl.recast(it.id, kind="not-a-real-kind")                   # an invalid kind is still blocked by validate()


def test_backlog_ops_item_must_have_specialist_expert(tmp_path):
    # Fails if:
    # (1) a kind=ops item keeps the default expert gideon-dev — dispatch.agent_for would launch a gideon-dev
    #     session outside the coordination gate, in the shared main checkout (ops gets no worktree), and
    #     verification would skip the git tree check, bypassing "code changes get a worktree and are verified";
    # (2) blocking only gideon-dev is not enough: expert=gideon (daily assistant, mode=daily) passes the
    #     domain coordination gate for any domain's write capabilities, so ops would bypass "ops belongs to
    #     its own domain expert" too — the check is `Expert.mode == "specialist"`, blocking daily (gideon)
    #     and development (gideon-dev) alike.
    bl = B.Backlog(tmp_path)
    with pytest.raises(B.BacklogError, match="gideon-dev"):
        bl.add("forgot to pick an expert", kind="ops")              # expert defaults to gideon-dev
    with pytest.raises(B.BacklogError, match="mode=daily"):
        bl.add("just give it to the assistant", kind="ops", expert="gideon")  # the daily assistant is not a domain expert
    it = bl.add("check a timezone issue", kind="ops", expert="gideon-ha")   # a real expert is fine
    with pytest.raises(B.BacklogError, match="gideon-dev"):
        bl.recast(it.id, expert="gideon-dev")                       # switching back to gideon-dev later is blocked too
    with pytest.raises(B.BacklogError, match="gideon"):
        bl.recast(it.id, expert="gideon")                            # switching to gideon is blocked too


def test_backlog_rejects_unknown_expert_and_block_without_reason(tmp_path):
    bl = B.Backlog(tmp_path)
    with pytest.raises(B.BacklogError, match="expert"):
        bl.add("x", expert="life-ha")
    it = bl.add("y")
    with pytest.raises(B.BacklogError, match="reason"):
        bl.transition(it.id, "block")


def test_backlog_active_order(tmp_path):
    bl = B.Backlog(tmp_path)
    low = bl.add("low", priority="P3")
    hi = bl.add("high", priority="P0")
    assert [i.id for i in bl.active()][:2] == [hi.id, low.id]


def test_backlog_roundtrip_escapes(tmp_path):
    bl = B.Backlog(tmp_path)
    it = bl.add('with "quotes" and\nnewline', notes="a\\b")
    got = bl.get(it.id)
    assert got.title == 'with "quotes" and\nnewline' and got.notes == "a\\b"


# ---------- knowledge ----------

def _kroot(tmp_path):
    (tmp_path / "knowledge").mkdir()
    return tmp_path


def test_knowledge_add_and_recall(tmp_path):
    root = _kroot(tmp_path)
    K.add(expert="gideon-calendar", slug="shared-calendar-notifies-sam", kind="pitfall",
          title="Editing the shared calendar notifies Sam", summary="The family travel calendar is shared with Sam; writes push shared-calendar change notices", tags=["icloud"], root=root)
    K.add(expert="gideon-ha", slug="kelvin-removed", kind="pitfall", title="kelvin parameter removed",
          summary="light.turn_on uses color_temp_kelvin", root=root)
    hits = K.recall("shared calendar writes", root=root)
    assert hits and hits[0][1].slug == "shared-calendar-notifies-sam"
    assert not K.recall("shared calendar", expert="gideon-ha", root=root)
    with pytest.raises(K.KnowledgeError, match="already exists"):
        K.add(expert="gideon-ha", slug="kelvin-removed", kind="pitfall", title="x", summary="y", root=root)


def test_knowledge_rejects_wrong_path(tmp_path):
    root = _kroot(tmp_path)
    p = root / "knowledge" / "gideon-ha" / "x-card.md"
    p.parent.mkdir()
    p.write_text('+++\nslug = "other"\nexpert = "gideon-ha"\nkind = "fact"\ntitle = "t"\nsummary = "s"\n'
                 'verified = "2026-10-17"\n+++\n')
    with pytest.raises(K.KnowledgeError, match="path must be"):
        K.load(root)


# ---------- commit gate ----------

@pytest.mark.parametrize("changes,msg,ok", [
    ([("M", "src/gideon/connectors/ha.py")], "fix", False),                                   # code change without tests
    ([("M", "src/gideon/connectors/ha.py"), ("M", "tests/test_connectors.py")], "fix", True),
    ([("M", "src/gideon/connectors/ha.py")], "fix\n\nTests: n/a — only reworded comments", True),  # waiver with a reason
    ([("M", "src/gideon/connectors/ha.py")], "fix\n\nTests: n/a — no", False),                  # reason too short
    ([("A", "src/gideon/connectors/tesla.py"), ("A", "tests/test_tesla.py")], "feat", False),  # new feature without docs
    ([("A", "src/gideon/connectors/tesla.py"), ("A", "tests/test_tesla.py"),
      ("A", "docs/design/tesla.md")], "feat", True),
    ([("M", "config/capabilities.toml"), ("M", "AGENTS.md")], "x", False),                     # touching only the entry layer does not count as sync
    ([("M", "docs/dev/workflow.md")], "docs", True),
    ([("M", "services/home_network_monitor/monitor.py"),
      ("M", "services/home_network_monitor/test_monitor.py")], "fix", True),
    # a test file at the top of services/ is itself a test (when TEST_RE knew only subdirectories, changing it alone counted as "code without tests")
    ([("M", "services/test_outbound_seal.py")], "test", True),
    ([("M", "src/gideon/connectors/ha.py"), ("D", "tests/test_connectors.py")], "fix", False),  # deleting a test doesn't count as having tests
])
def test_commit_gate_judge(changes, msg, ok):
    assert G.judge(changes, msg).ok is ok


def test_commit_gate_real_git(tmp_path):
    # End to end: stage a code file in a real git repo; no tests -> rejected; tests added -> accepted
    r = tmp_path / "r"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "src").mkdir()
    (r / "src" / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    msg = tmp_path / "msg"
    msg.write_text("feat\n\nDocs-Sync: n/a — the test repo has no design docs\n")
    assert G.check(r, msg) == 1
    (r / "tests").mkdir()
    (r / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    assert G.check(r, msg) == 0
    assert "Docs-Sync" in (r / ".git" / "gideon-gate-waivers.log").read_text()


def test_commit_msg_hook_installed():
    assert (ROOT / "githooks" / "commit-msg").stat().st_mode & 0o111


# ---------- expert knowledge sync gate ----------

def _fake_card(expert="gideon-ha", path="docs/features/x.md", paths=("src/gideon/connectors/x.py",), design=()):
    return F.Card(id="x", title="t", summary="s", expert=expert, path=path, paths=paths, design=design)


def _fake_reg(expert_id, mode):
    from gideon.config import Expert, Registry
    return Registry(experts=(Expert(id=expert_id, title="t", mode=mode, summary="s"),),
                    capabilities=(), machines=(), actors=())


def test_knowledge_sync_required_for_specialist_code_change(tmp_path):
    # Fails if: code owned by an expert changes and this gate stays silent
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/x.py")]
    problems, waiver, consumed = G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                                           reg=_fake_reg("gideon-ha", "specialist"))
    assert problems and "gideon-ha" in problems[0] and waiver == "" and consumed == []


def test_knowledge_sync_satisfied_by_knowledge_card_touch(tmp_path):
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/x.py"), ("A", "knowledge/gideon-ha/new-thing.md")]
    assert G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                     reg=_fake_reg("gideon-ha", "specialist")) == ([], "", [])


def test_knowledge_sync_satisfied_by_claim_without_git_tracking(tmp_path):
    # Fails if: the gate only looks at the staging area — once knowledge cards live in the DB, knowledge/ is not in git
    from gideon.dev import claims as CL
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/x.py")]
    CL.claim(tmp_path, "some-session", ["knowledge/gideon-ha/new-thing.md"])
    problems, waiver, consumed = G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                                           reg=_fake_reg("gideon-ha", "specialist"))
    assert problems == [] and waiver == "" and len(consumed) == 1
    assert consumed[0][0] == "knowledge/gideon-ha/new-thing.md"


def test_knowledge_sync_satisfied_by_feature_card_touch(tmp_path):
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/x.py"), ("M", "docs/features/x.md")]
    assert G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                     reg=_fake_reg("gideon-ha", "specialist")) == ([], "", [])


def test_knowledge_sync_satisfied_by_design_doc_touch(tmp_path):
    card = _fake_card(design=("docs/design/x.md",))
    changes = [("M", "src/gideon/connectors/x.py"), ("M", "docs/design/x.md")]
    assert G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                     reg=_fake_reg("gideon-ha", "specialist")) == ([], "", [])


def test_knowledge_sync_waived_with_reason(tmp_path):
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/x.py")]
    problems, waiver, consumed = G.knowledge_sync_problems(
        tmp_path, changes, "msg\n\nKnowledge: n/a — pure rename, no new knowledge", [card],
        reg=_fake_reg("gideon-ha", "specialist"))
    assert problems == [] and waiver == "Knowledge: pure rename, no new knowledge" and consumed == []


def test_knowledge_sync_ignores_non_specialist_experts(tmp_path):
    # Fails if: code owned by gideon-dev / gideon (development / daily) is also required to carry knowledge cards — that is not how they close work
    card = _fake_card(expert="gideon-dev")
    changes = [("M", "src/gideon/connectors/x.py")]
    assert G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                     reg=_fake_reg("gideon-dev", "development")) == ([], "", [])


def test_knowledge_sync_not_satisfied_by_unrelated_card_of_same_expert(tmp_path):
    # Fails if: the check aggregates per expert — changing code owned by card A and touching an unrelated card B
    # of the same expert slips through without syncing this card
    card_a = _fake_card(expert="gideon-ha", path="docs/features/a.md", paths=("src/gideon/connectors/a.py",))
    card_b = _fake_card(expert="gideon-ha", path="docs/features/b.md", paths=("src/gideon/connectors/b.py",))
    changes = [("M", "src/gideon/connectors/a.py"), ("M", "docs/features/b.md")]
    problems, waiver, consumed = G.knowledge_sync_problems(tmp_path, changes, "msg", [card_a, card_b],
                                                           reg=_fake_reg("gideon-ha", "specialist"))
    assert problems and waiver == "" and consumed == []


def test_knowledge_sync_ignores_unmatched_code(tmp_path):
    card = _fake_card()
    changes = [("M", "src/gideon/connectors/other.py")]           # does not match this card's paths
    assert G.knowledge_sync_problems(tmp_path, changes, "msg", [card],
                                     reg=_fake_reg("gideon-ha", "specialist")) == ([], "", [])


# ---------- mutate ----------

def test_mutation_probe_detects_teeth_and_toothless(tmp_path):
    r = tmp_path / "r"
    (r / "src" / "m").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "src" / "m" / "__init__.py").write_text("def add(a, b):\n    return a + b\n")
    (r / "tests" / "test_m.py").write_text("from m import add\n\ndef test_add():\n    assert add(2, 3) == 5\n\n"
                                           "def test_weak():\n    assert add(1, 1) is not None\n")
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    rc, msg = M.probe("src/m/__init__.py", "return a + b", "return a - b", "tests/test_m.py::test_add", root=r)
    assert rc == 0 and "HAS TEETH" in msg
    rc, msg = M.probe("src/m/__init__.py", "return a + b", "return a - b", "tests/test_m.py::test_weak", root=r)
    assert rc == 1 and "NO TEETH" in msg
    assert M.probe("src/m/__init__.py", "nope", "x", "tests/test_m.py", root=r)[0] == 2


def test_backlog_auto_flag_roundtrip_and_transitions(tmp_path):
    # Fails if: the auto field is not persisted / not read back; auto|manual changes other state; a done item can still be auto-dispatched
    bl = B.Backlog(tmp_path)
    it = bl.add("can run overnight unattended", auto=True)
    assert bl.get(it.id).auto is True and "auto-dispatch allowed" in bl.get(it.id).log[0]["text"]
    assert bl.transition(it.id, "manual").auto is False
    got = bl.transition(it.id, "auto")
    assert got.auto is True and got.status == "open"
    bl.transition(it.id, "done", "e;实测: n/a — fake item in a test")
    with pytest.raises(B.BacklogError, match="nothing to dispatch"):
        bl.transition(it.id, "manual")


def test_backlog_old_file_without_auto_reads_false(tmp_path):
    # Fails if: after adding the field, old item files (no auto line) fail to load or count as auto-dispatchable
    bl = B.Backlog(tmp_path)
    it = bl.add("old")
    p = tmp_path / B.DIR / f"{it.id}.toml"
    p.write_text("\n".join(x for x in p.read_text().splitlines() if not x.startswith("auto =")) + "\n")
    assert bl.get(it.id).auto is False


def test_backlog_cli_add_auto(tmp_path, monkeypatch, capsys):
    # Fails if: `backlog add --auto` is not passed through
    from gideon.dev import cli as DCLI
    monkeypatch.setattr(B.C, "REPO_ROOT", tmp_path)
    assert DCLI.main(["backlog", "add", "--title", "x", "--auto"]) == 0
    [it] = B.Backlog(tmp_path).items()
    assert it.auto is True
    assert DCLI.main(["backlog", "manual", it.id]) == 0
    assert B.Backlog(tmp_path).get(it.id).auto is False


def test_backlog_cli_add_depends_on(tmp_path, monkeypatch):
    # Fails if: `backlog add` does not expose --depends-on — when intake created only one of two items, a human
    # adding the second cannot wire the dependency, and auto-dispatch bypasses "config after code lands"
    from gideon.dev import cli as DCLI
    monkeypatch.setattr(B.C, "REPO_ROOT", tmp_path)
    assert DCLI.main(["backlog", "add", "--title", "change code"]) == 0
    [code] = B.Backlog(tmp_path).items()
    assert DCLI.main(["backlog", "add", "--title", "change config", "--kind", "ops", "--expert", "gideon-ha",
                      "--depends-on", code.id]) == 0
    ops = [i for i in B.Backlog(tmp_path).items() if i.title == "change config"][0]
    assert ops.depends_on == [code.id]


# ---------- attaching feature-card ids (require-backlog-read) ----------

def test_backlog_cards_roundtrip_and_transitions(tmp_path):
    # Fails if: the cards field is not persisted / read back; empty text clears it; ids with uppercase / underscore / spaces are stored; no dedup or sort
    bl = B.Backlog(tmp_path)
    it = bl.add("with cards", cards=["alpha", "beta"])
    assert bl.get(it.id).cards == ["alpha", "beta"]
    with pytest.raises(B.BacklogError, match="cards needs"):
        bl.transition(it.id, "cards")                           # empty text may not clear (it attaches / changes, never clears)
    got = bl.transition(it.id, "cards", "gamma, alpha, gamma")
    assert got.cards == ["alpha", "gamma"]                       # full replace + dedup + sort
    assert bl.get(it.id).cards == ["alpha", "gamma"]


def test_backlog_rejects_bad_card_id_shape(tmp_path):
    # Fails if: card id shape is not validated and ids with uppercase / underscore / spaces are stored (the write gate matches file names exactly, so they would be useless)
    bl = B.Backlog(tmp_path)
    with pytest.raises(B.BacklogError, match="cards"):
        bl.add("x", cards=["Not_Valid"])
    it = bl.add("y")
    with pytest.raises(B.BacklogError, match="cards"):
        bl.transition(it.id, "cards", "a b")


def test_backlog_old_file_without_cards_reads_empty(tmp_path):
    # Fails if: after adding the field, old item files (no cards line) fail to load or raise
    bl = B.Backlog(tmp_path)
    it = bl.add("old")
    p = tmp_path / B.DIR / f"{it.id}.toml"
    p.write_text("\n".join(x for x in p.read_text().splitlines() if not x.startswith("cards =")) + "\n")
    assert bl.get(it.id).cards == []


def test_open_items_for_card(tmp_path):
    # Fails if: wrong association (other cards match) / closed items count as open / a malformed cache file breaks the whole query / a missing directory raises
    assert B.open_items_for_card(tmp_path, "alpha") == []        # no directory at all
    bl = B.Backlog(tmp_path)
    it1 = bl.add("on alpha", cards=["alpha"])
    it2 = bl.add("on alpha and beta", cards=["alpha", "beta"])
    bl.add("only beta", cards=["beta"])
    assert {i.id for i in B.open_items_for_card(tmp_path, "alpha")} == {it1.id, it2.id}
    bl.transition(it1.id, "done", "e;实测: n/a — fake item in a test")
    assert {i.id for i in B.open_items_for_card(tmp_path, "alpha")} == {it2.id}       # closed items no longer count as open
    (tmp_path / B.DIR / "bl-deadbeef.toml").write_text("title = \n")                  # malformed cache file
    assert {i.id for i in B.open_items_for_card(tmp_path, "alpha")} == {it2.id}       # skipped, no crash


def test_open_items_for_card_parses_each_file_once(tmp_path, monkeypatch):
    # Without a cache every query re-parses all item files with tomllib; the budget check is O(files x cards x items) and never finishes
    bl = B.Backlog(tmp_path)
    for i in range(5):
        bl.add(f"t{i}", cards=["alpha"])
    B.open_items_for_card(tmp_path, "alpha")
    calls = []
    real = B.parse
    monkeypatch.setattr(B, "parse", lambda p: (calls.append(p), real(p))[1])
    for _ in range(10):
        B.open_items_for_card(tmp_path, "alpha")
    assert calls == []                                    # file unchanged -> not re-parsed
    p = next((tmp_path / B.DIR).glob("*.toml"))
    p.write_text(p.read_text() + "\n# x\n")
    B.open_items_for_card(tmp_path, "alpha")
    assert calls == [p]                                   # re-parsed only after a change


def test_backlog_cli_card_checks_real_cards(tmp_path, monkeypatch, capsys):
    # Fails if: `--card` / `cards --text` with a typo'd id is stored unnoticed
    from gideon.dev import cli as DCLI
    monkeypatch.setattr(B.C, "REPO_ROOT", tmp_path)
    (tmp_path / "docs" / "design").mkdir(parents=True)
    (tmp_path / "docs" / "design" / "x.md").write_text("design\n")
    (tmp_path / "docs" / "features").mkdir()
    (tmp_path / "docs" / "features" / "alpha.md").write_text(
        '+++\nid = "alpha"\ntitle = "t"\nsummary = "s"\nexpert = "gideon-dev"\npaths = ["src/alpha/**"]\n'
        'design = ["docs/design/x.md"]\n+++\n'
        "body\n")
    assert DCLI.main(["backlog", "add", "--title", "x", "--card", "nope"]) == 2
    assert "no such feature cards" in capsys.readouterr().out
    assert B.Backlog(tmp_path).items() == []                      # nothing half-written on rejection
    assert DCLI.main(["backlog", "add", "--title", "x", "--card", "alpha"]) == 0
    [it] = B.Backlog(tmp_path).items()
    assert it.cards == ["alpha"]
    assert DCLI.main(["backlog", "cards", it.id, "--text", "alpha,bogus"]) == 2
    assert B.Backlog(tmp_path).get(it.id).cards == ["alpha"]       # no partial edit on rejection
    assert DCLI.main(["backlog", "cards", it.id, "--text", "alpha"]) == 0
    assert B.Backlog(tmp_path).get(it.id).cards == ["alpha"]
