# -*- coding: utf-8 -*-
"""Feature cards + reading budget: card format, repo-wide coverage, budget, write gate, commit gate (docs matched per card + receipts), Qwen wiring, context read pack."""
from __future__ import annotations

import io
import json
import re
import shutil
import warnings
import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import commitgate as G
from gideon.dev import features as F
from gideon.dev import hooks
from gideon.dev import rules as RL

ROOT = Path(__file__).resolve().parents[1]


# ---------- in-repo locks ----------

def test_repo_cards_valid_and_small():
    # Red when: a card's frontmatter is broken / points to a missing design doc or test / a single card exceeds 3KB
    cards = F.load_cards(ROOT)
    assert len(cards) >= 10
    big = [c.path for c in cards if (ROOT / c.path).stat().st_size > F.CARD_MAX_BYTES]
    assert not big, f"feature cards exceed {F.CARD_MAX_BYTES} bytes: {big} (move detail into a design doc)"


def test_every_card_expert_is_registered():
    # Red when: a card's expert field holds an id not registered in config/experts.toml (feature-ownership hard gate)
    reg = C.load(ROOT / "config")
    cards = F.load_cards(ROOT)
    assert F.unregistered_experts(cards, reg) == []


def test_unregistered_experts_pure_function():
    # Red when: unregistered_experts fails to detect an unregistered expert (duck-typed reg; must not call the C.registry() singleton)
    reg = C.load(ROOT / "config")
    good = F.Card(id="g", title="t", summary="s", expert="gideon-dev", path="docs/features/g.md", paths=("a",))
    bad = F.Card(id="b", title="t", summary="s", expert="gideon-nope", path="docs/features/b.md", paths=("b",))
    assert F.unregistered_experts([good], reg) == []
    assert F.unregistered_experts([good, bad], reg) == ["docs/features/b.md: expert 'gideon-nope' is not registered"]


def test_every_code_file_covered_ratchet():
    # Red when: a new code file has no covering card; or uncovered.txt entries already covered / deleted are not removed (only shrinks)
    allowed = F.allowed_uncovered(ROOT)
    missing = F.uncovered(ROOT)
    new = sorted(set(missing) - allowed)
    assert not new, f"these code files have no feature card (add them to an existing card's paths or create a card): {new}"
    stale = sorted(allowed - set(missing))
    assert not stale, f"these uncovered.txt entries are covered or gone; remove them: {stale}"


def test_code_files_scan_scope():
    # Red when: the coverage scan misses bin/ scripts or js / sh under services, or counts README / __pycache__ as code
    files = set(F.code_files(ROOT))
    assert {"bin/gideon-dev", "bin/gideon-python", "src/gideon/dev/features.py",
            "services/bark_server/src/server.js", "services/android_checkin/auto_checkin/alex/gate.sh"} <= files
    assert not any(f.endswith(".md") or "__pycache__" in f for f in files)


def test_every_code_file_within_read_budget():
    # Red when: the entry layer / rules / cards grow so some code file's read pack exceeds the budget (slim down first; don't casually raise the budget)
    b = F.load_budget(ROOT)
    assert b.max_bytes == F.INITIAL_BUDGET or len(b.ceiling_reason) >= 10
    assert F.over_budget(ROOT) == []


def test_pack_sizes_loads_cards_once_and_skips_backlog(monkeypatch):
    # Red when: budget stats re-read all cards / rescan all backlog files per code file -> O(files x (cards + items)), hanging pre-push
    from gideon.dev import backlog as BL
    loads = []
    real = F.load_cards
    monkeypatch.setattr(F, "load_cards", lambda r: (loads.append(1), real(r))[1])
    monkeypatch.setattr(BL, "open_items_for_card", lambda *a: pytest.fail("budget stats must not scan the backlog"))
    F.pack_sizes(ROOT)
    assert len(loads) == 1


def test_largest_pack_leaves_headroom():
    # Red when: the largest read pack eats 85% of the budget (the global layer grew; one more global rule would push hundreds of files over)
    top = F.pack_sizes(ROOT)[0]
    assert top[1] <= F.load_budget(ROOT).max_bytes * 0.85, top
    # warning != red: <10% headroom only lists files (see test_near_budget_warns_but_not_red)
    for f, n in F.near_budget(ROOT):
        warnings.warn(f"read pack headroom below 10%: {f} {n} bytes", stacklevel=1)


def test_design_docs_fit_one_page():
    # Red when: a docs/design page exceeds 8KB without being split
    big = [p.name for p in (ROOT / "docs" / "design").glob("*.md") if len(p.read_bytes()) > F.DESIGN_DOC_MAX_BYTES]
    assert not big, f"docs/design pages exceed {F.DESIGN_DOC_MAX_BYTES} bytes, split them: {big}"


def test_agents_gate_table_one_line_per_gate_with_card():
    # Red if: the AGENTS.md hard-gate table puts detail back into the entry layer (multi-line / too long rows) or points to a missing feature card
    # (the table is generated from config/gates.toml; the last column is the card id = docs/features/<id>.md)
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    sec = re.split(r"^## (?:硬闸|Hard gates).*$", text, maxsplit=1, flags=re.M)[1].split("\n## ", 1)[0]
    rows = [ln for ln in sec.splitlines() if ln.startswith("| ") and not ln.startswith(("| 闸", "| Gate", "| ---"))]
    assert len(rows) >= 8
    for ln in rows:
        assert len(ln) <= 160, f"hard-gate table row too long, move detail into the card: {ln}"
        card = ln.rstrip(" |").rsplit("|", 1)[-1].strip()
        assert re.fullmatch(r"[a-z0-9-]+", card) and (ROOT / "docs/features" / f"{card}.md").exists(), \
            f"hard-gate table row doesn't point to an existing feature card: {ln}"


# ---------- temp repo ----------

CARD = """+++
id = "{id}"
title = "t"
summary = "s"
expert = "gideon-dev"
paths = {paths}
design = ["docs/design/x.md"]
+++
body
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    shutil.copytree(ROOT / "rules", r / "rules")
    for f in ("AGENTS.md", "REVIEW_GUIDE.md"):
        shutil.copy(ROOT / f, r / f)
    for f in {e.split("::")[0] for x in RL.load_rules(ROOT) for e in x.enforced_by}:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        if not (r / f).exists():
            (r / f).write_text("")
    (r / "docs" / "design").mkdir(parents=True)
    (r / "docs" / "design" / "x.md").write_text("design doc\n")
    (r / "docs" / "features").mkdir()
    (r / "docs" / "features" / "alpha.md").write_text(CARD.format(id="alpha", paths='["src/alpha/**"]'))
    (r / "src" / "alpha").mkdir(parents=True)
    (r / "src" / "alpha" / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    for k in ("GIDEON_SESSION", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(k, raising=False)
    return r


def _read_rules_only(r: Path, session: str) -> None:
    rec = RL.Receipts(r, session)
    for f, _ in RL.required_for(r, RL.load_rules(r), []):
        rec.mark(f)


@pytest.fixture
def repo_cfg(repo):
    """Like `repo`, plus the real `config/` (backlog.Item.validate checks expert registration; GIDEON_BACKLOG_STORE=file
    is pinned, so copying config/backlog.toml never connects to the DB). Only tests calling `Backlog.add()` in this temp repo need it."""
    shutil.copytree(ROOT / "config", repo / "config", dirs_exist_ok=True)
    return repo


def test_card_parse_errors(repo):
    # Red when: no error for a card missing fields / id not matching the file name / pointing to a missing design doc
    bad = repo / "docs" / "features" / "beta.md"
    for text, why in [("no frontmatter", "frontmatter"),
                      (CARD.format(id="other", paths='["x"]'), "file name"),
                      (CARD.format(id="beta", paths="[]"), "paths"),
                      (CARD.format(id="beta", paths='["x"]').replace('expert = "gideon-dev"\n', ""), "expert"),
                      (CARD.format(id="beta", paths='["x"]').replace("docs/design/x.md", "docs/nope.md"), "missing")]:
        bad.write_text(text)
        with pytest.raises(F.FeatureError, match=why):
            F.load_cards(repo)


def test_budget_raise_needs_reason(repo):
    # Red when: raising the budget passes without a reason (ceiling_reason becomes meaningless)
    p = repo / F.BUDGET_FILE
    p.write_text("max_bytes = 30000\n")
    with pytest.raises(F.FeatureError, match="ceiling_reason"):
        F.load_budget(repo)
    p.write_text('max_bytes = 30000\nceiling_reason = "calendar card must carry the RRULE notes, cannot be split"\n')
    assert F.load_budget(repo).max_bytes == 30000
    p.write_text("max_bytes = 20000\n")
    assert F.load_budget(repo).max_bytes == 20000          # lowering needs no reason


def test_over_budget_detected(repo):
    # Red when: an over-budget read pack goes undetected (the budget lock fails)
    (repo / F.BUDGET_FILE).write_text("max_bytes = 100\n")
    assert "src/alpha/a.py" in [f for f, _ in F.over_budget(repo)]
    (repo / F.BUDGET_FILE).write_text("max_bytes = 24000\n")
    assert F.over_budget(repo) == []


def test_near_budget_warns_but_not_red(repo):
    # Red when: a pack with <10% headroom is missing from the warning list, or "near" is treated as "over" (should warn, not fail); over-budget still goes to over_budget
    n = dict(F.pack_sizes(repo))["src/alpha/a.py"]
    (repo / F.BUDGET_FILE).write_text(f"max_bytes = {int(n / 0.95)}\n")     # n falls between 90% and 100%
    assert "src/alpha/a.py" in [f for f, _ in F.near_budget(repo)] and "src/alpha/a.py" not in [f for f, _ in F.over_budget(repo)]
    (repo / F.BUDGET_FILE).write_text(f"max_bytes = {n - 1}\n")             # over: red, no longer listed as a warning
    assert "src/alpha/a.py" not in [f for f, _ in F.near_budget(repo)] and "src/alpha/a.py" in [f for f, _ in F.over_budget(repo)]
    (repo / F.BUDGET_FILE).write_text(f"max_bytes = 24000\n")             # plenty of headroom: both empty
    assert "src/alpha/a.py" not in [f for f, _ in F.near_budget(repo) + F.over_budget(repo)]


def test_uncovered_listed(repo):
    # Red when: bin scripts without a covering card are not listed, or covered files are listed by mistake
    (repo / "bin").mkdir(exist_ok=True)
    (repo / "bin" / "tool").write_text("#!/bin/sh\n")
    got = F.uncovered(repo)
    assert "bin/tool" in got and "src/alpha/a.py" not in got


def test_write_gate_requires_card(repo):
    # Red when: a file governed by a card can be written without reading the card; or old receipts still count after the card changed
    _read_rules_only(repo, "s1")
    rc, msg = hooks.pre_write("s1", [str(repo / "src/alpha/a.py")])
    assert rc == 2 and "docs/features/alpha.md" in msg and "context --session s1" in msg
    assert hooks.pre_write("s1", [str(repo / "src/other.py")]) == (0, "")     # files without a card are not subject to the card gate
    RL.Receipts(repo, "s1").mark("docs/features/alpha.md")
    assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")]) == (0, "")
    card = repo / "docs/features/alpha.md"
    card.write_text(card.read_text() + "one more sentence\n")
    assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")])[0] == 2


def test_broken_card_blocks_except_fixing_cards(repo):
    # Red when: code can still be changed with a malformed card (fail-open), or fixing the card itself is blocked
    _read_rules_only(repo, "s1")
    (repo / "docs/features/alpha.md").write_text("broken")
    rc, msg = hooks.pre_write("s1", [str(repo / "src/x.py")])
    assert rc == 2 and "feature card" in msg
    assert hooks.pre_write("s1", [str(repo / "docs/features/alpha.md")]) == (0, "")


def _feed(monkeypatch, event, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks._main(event)


def test_post_edit_of_card_counts_as_read(repo, monkeypatch):
    # Red when: Claude just edited a card and is then blocked by that same card when editing code
    _read_rules_only(repo, "s1")
    card = repo / "docs/features/alpha.md"
    card.write_text(card.read_text() + "one edit\n")
    _feed(monkeypatch, "post-edit", {"session_id": "s1", "tool_input": {"file_path": str(card)}})
    assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")]) == (0, "")


def test_post_edit_of_agents_and_rules_counts_as_read(repo, monkeypatch):
    # red if: right after editing AGENTS.md / a rule file with the write tool, writing another file is blocked by the version just written (demands a re-read);
    # ordinary docs (not in the required pack) shouldn't get a receipt on the side
    _read_rules_only(repo, "s1")
    RL.Receipts(repo, "s1").mark("docs/features/alpha.md")
    rule = repo / next(f for f, _ in RL.required_for(repo, RL.load_rules(repo), []) if f.startswith("rules/"))
    for f in (repo / "AGENTS.md", rule):
        for need, _ in RL.unread(repo, "s1", [str(f.relative_to(repo))]):
            RL.Receipts(repo, "s1").mark(need)                      # required pack for editing it
        assert hooks.pre_write("s1", [str(f)]) == (0, "")       # write tool's pre-write: that version was read before writing
        f.write_text(f.read_text() + "\none change\n")
        assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")])[0] == 2       # changed, not recorded → blocked (locks the premise)
        _feed(monkeypatch, "post-edit", {"session_id": "s1", "tool_input": {"file_path": str(f)}})
        assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")]) == (0, ""), f
    design = repo / "docs/design/x.md"
    _feed(monkeypatch, "post-edit", {"session_id": "s1", "tool_input": {"file_path": str(design)}})
    assert not RL.Receipts(repo, "s1").has("docs/design/x.md")


def test_post_edit_of_never_read_rule_is_not_a_receipt(repo, monkeypatch):
    # red if: a rule file never read in full gets a free receipt after a partial edit with the write tool
    rule = next(f for f, _ in RL.required_for(repo, RL.load_rules(repo), []) if f.startswith("rules/"))
    _feed(monkeypatch, "post-edit", {"session_id": "s9", "tool_input": {"file_path": str(repo / rule)}})
    assert not RL.Receipts(repo, "s9").has(rule)


def test_post_edit_of_rule_changed_by_others_since_read_is_not_a_receipt(repo, monkeypatch):
    # red if: after reading the old version and another session changing it, a partial edit yields a receipt for the whole file including their change
    _read_rules_only(repo, "s1")
    rule = repo / next(f for f, _ in RL.required_for(repo, RL.load_rules(repo), []) if f.startswith("rules/"))
    rule.write_text(rule.read_text() + "\na line added by another session\n")
    hooks.pre_write("s1", [str(rule)])                           # pre-write receipt is stale: no "read that version"
    rule.write_text(rule.read_text() + "\na line changed by this session\n")
    _feed(monkeypatch, "post-edit", {"session_id": "s1", "tool_input": {"file_path": str(rule)}})
    assert not RL.Receipts(repo, "s1").has(str(rule.relative_to(repo)))


def test_qwen_read_offset_one_is_not_full_read(repo, monkeypatch):
    # red if: Qwen read_file's offset counts from 0, offset=1 skips the first line yet records a full receipt
    _read_rules_only(repo, "s1")
    card = repo / "docs/features/alpha.md"
    _feed(monkeypatch, "post-read", {"session_id": "s1", "tool_input": {"absolute_path": str(card), "offset": 1}})
    assert not RL.Receipts(repo, "s1").has("docs/features/alpha.md")
    _feed(monkeypatch, "post-read", {"session_id": "s1", "tool_input": {"absolute_path": str(card), "offset": 0}})
    assert RL.Receipts(repo, "s1").has("docs/features/alpha.md")



def test_post_read_offset_one_without_limit_counts(repo, monkeypatch):
    # red if: Read with offset=1 and no limit (= full read from the start) records no receipt and stays blocked; a mid-file start / with a limit records one
    _read_rules_only(repo, "s1")
    card = repo / "docs/features/alpha.md"
    for ti in ({"offset": 5}, {"limit": 3}, {"offset": 1, "limit": 3}):
        _feed(monkeypatch, "post-read", {"session_id": "s1", "tool_input": {"file_path": str(card), **ti}})
        assert not RL.Receipts(repo, "s1").has("docs/features/alpha.md"), ti
    _feed(monkeypatch, "post-read", {"session_id": "s1", "tool_input": {"file_path": str(card), "offset": 1}})
    assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")]) == (0, "")


# ---------- open backlog items on a card are ⛔ not required reading, only hinted ----------

def test_required_for_excludes_open_backlog_linked_to_card(repo_cfg):
    # red if: open items on a card get merged into the required list again (dozens per card: editing one rule file meant reading dozens of files)
    from gideon.dev import backlog as BL
    repo = repo_cfg
    it = BL.Backlog(repo).add("leftover issue on the card", cards=["alpha"])
    need = dict(RL.required_for(repo, RL.load_rules(repo), ["src/alpha/a.py"]))
    assert "docs/features/alpha.md" in need                     # the card itself is still required
    assert not any(f.startswith(str(BL.DIR) + "/") for f in need), need
    assert it.id not in " ".join(need.values())


def test_write_gate_does_not_require_open_backlog(repo_cfg):
    # red if: rules and card read, an open item on the card unread, and the write gate still blocks
    from gideon.dev import backlog as BL
    repo = repo_cfg
    BL.Backlog(repo).add("leftover issue on the card", cards=["alpha"])
    _read_rules_only(repo, "s1")
    RL.Receipts(repo, "s1").mark("docs/features/alpha.md")
    assert hooks.pre_write("s1", [str(repo / "src/alpha/a.py")]) == (0, "")


def test_render_pack_hints_open_backlog_without_bundling(repo_cfg):
    # red if: the pack doesn't end with a hint of the card's open items (can't be found), or stuffs their full text into the pack; still hints after closing
    from gideon.dev import backlog as BL
    repo = repo_cfg
    bl = BL.Backlog(repo)
    items = [bl.add(f"leftover {i}", cards=["alpha"], notes="n" * 5000) for i in range(RL.HINT_IDS + 1)]
    text, files = F.render_pack(repo, ["src/alpha/a.py"])
    ids = sorted(it.id for it in items)                  # hint lists the first HINT_IDS by cache file name (= id, random): ⛔ don't assert "the first created" is in it (flaky ~1/7)
    assert f"alpha: {len(items)} (" in text and ids[0] in text and ids[-1] not in text and " …" in text
    assert "n" * 5000 not in text and not any(f.startswith(str(BL.DIR)) for f in files)
    for it in items:
        bl.transition(it.id, "done", "e;实测: n/a — fake backlog item in a test")
    assert RL.open_backlog_hint(repo, ["src/alpha/a.py"]) == ""


def test_qwen_pre_gates_write_and_shell(repo, monkeypatch, capsys):
    # Red when: qwen-pre is not wired to the write gate / dead-command gate (Qwen's write_file, edit, run_shell_command get around)
    base = {"session_id": "q1", "cwd": str(repo)}
    # src/alpha/a.py is in CODE_DIRS: qwen-pre without agent_type is always judged as main session, so the coordination gate
    # blocks before the rules write gate (same order as Claude pre-write, see docs/design/agent-gate-parity.md)
    for tool, ti in [("write_file", {"file_path": str(repo / "src/alpha/a.py"), "content": "x"}),
                     ("run_shell_command", {"command": "echo x > src/alpha/a.py"})]:
        assert _feed(monkeypatch, "qwen-pre", {**base, "tool_name": tool, "tool_input": ti}) == 2, tool
        assert "main session only coordinates" in capsys.readouterr().err
    # README.md is not in CODE_DIRS, so the coordination gate ignores it and the rules write gate applies (rules not read)
    assert _feed(monkeypatch, "qwen-pre",
                 {**base, "tool_name": "edit",
                  "tool_input": {"file_path": str(repo / "README.md"), "old_string": "a", "new_string": "b"}}) == 2
    assert "rules write gate" in capsys.readouterr().err
    assert _feed(monkeypatch, "qwen-pre", {**base, "tool_name": "run_shell_command",
                                           "tool_input": {"command": "git commit --no-verify -m x"}}) == 2
    assert "no-verify" in capsys.readouterr().err
    assert _feed(monkeypatch, "qwen-pre", {**base, "tool_name": "run_shell_command",
                                           "tool_input": {"command": "cat README.md"}}) == 0


def test_qwen_read_file_records_receipt(repo, monkeypatch):
    # Red when: Qwen read_file (absolute_path) reading the card records no receipt, so the gate still blocks after reading
    _read_rules_only(repo, "q1")
    card = repo / "docs/features/alpha.md"
    _feed(monkeypatch, "post-read", {"session_id": "q1", "tool_name": "read_file",
                                     "tool_input": {"absolute_path": str(card)}})
    assert hooks.pre_write("q1", [str(repo / "src/alpha/a.py")]) == (0, "")


def test_qwen_wiring_uses_same_entry():
    # Red when: .qwen/settings.json is not wired / wired to the wrong events or misses the write-file, shell, read-file tools
    cfg = json.loads((ROOT / ".qwen/settings.json").read_text())
    pre = cfg["hooks"]["PreToolUse"]
    matchers = " ".join(g["matcher"] for g in pre)
    assert all(t in matchers for t in ("write_file", "edit", "run_shell_command"))
    assert any(h["command"].endswith("bin/gideon-dev hook qwen-pre") for g in pre for h in g["hooks"])
    post = cfg["hooks"]["PostToolUse"]
    assert any("read_file" in g["matcher"] and g["hooks"][0]["command"].endswith("hook post-read") for g in post)


def test_context_pack_prints_and_records(repo, capsys):
    # Red when: the context pack misses cards / rules, or records no receipts (Qwen still blocked after reading the pack)
    from gideon.dev import cli
    assert cli.main(["context", "--session", "q2", "--files", "src/alpha/a.py"]) == 0
    out = capsys.readouterr().out
    assert "===== docs/features/alpha.md =====" in out and "===== AGENTS.md =====" in out
    assert "budget" in out and "docs/design/x.md" in out             # design docs are only listed as on-demand
    assert "===== docs/design/x.md" not in out
    assert hooks.pre_write("q2", [str(repo / "src/alpha/a.py")]) == (0, "")
    assert cli.main(["context", "--list", "--session", "q3", "--files", "src/alpha/a.py"]) == 0
    assert "=====" not in capsys.readouterr().out
    assert hooks.pre_write("q3", [str(repo / "src/alpha/a.py")])[0] == 2   # --list does not count as reading


# ---------- commit gate ----------

def _cards(repo):
    return F.load_cards(repo)


def test_expert_ownership_problems_only_checks_when_registry_files_touched():
    # Use the real repo (repo_cfg copies only config/, not services/; pm2 service script paths don't exist in that fake repo
    # and would be misjudged by unrelated load_services validation — this needs a real repo with a full services/ dir).
    # Red when: the whole config/*.toml is read even though capabilities/services/feature cards weren't touched (wasted work);
    # or not checked although they were (new capability / service / card missing an owner slips through)
    cards = F.load_cards(ROOT)
    assert G.expert_ownership_problems(ROOT, [("M", "src/gideon/dev/relay.py")], cards) == []
    assert G.expert_ownership_problems(ROOT, [("M", "docs/features/relay.md")], cards) == []    # the card's expert is fine


def test_expert_ownership_problems_catches_unregistered_card_expert(repo_cfg):
    repo = repo_cfg
    card = repo / "docs/features/alpha.md"
    card.write_text(card.read_text().replace('expert = "gideon-dev"', 'expert = "gideon-nope"'))
    probs = G.expert_ownership_problems(repo, [("M", "docs/features/alpha.md")], _cards(repo))
    assert probs and "gideon-nope" in probs[0]


def test_expert_ownership_problems_catches_broken_capabilities_toml(repo_cfg):
    repo = repo_cfg
    caps = repo / "config" / "capabilities.toml"
    caps.write_text(caps.read_text() +
                    '\n[[capability]]\nid = "x.broken"\ntitle = "t"\nkind = "read"\nstatus = "proposed"\n')
    probs = G.expert_ownership_problems(repo, [("M", "config/capabilities.toml")], [])
    assert probs and "missing field expert" in probs[0]


def test_expert_ownership_problems_catches_broken_services_toml(repo_cfg):
    repo = repo_cfg
    svc = repo / "config" / "services.toml"
    svc.write_text(svc.read_text() +
                   '\n[[service]]\nid = "y.broken"\ntitle = "t"\nhost = "server"\nkind = "manual"\n'
                   'note = "test"\nsuccess = "none"\nsuccess_note = "test"\n')
    probs = G.expert_ownership_problems(repo, [("M", "config/services.toml")], [])
    assert probs and "missing field owner" in probs[0]


def test_commit_docs_sync_per_card(repo):
    # Red when: changed card-governed code can be committed without updating that card / its design doc; or updating some other doc counts
    cards = _cards(repo)
    code = [("M", "src/alpha/a.py"), ("M", "tests/test_a.py")]
    assert not G.judge(code, "fix", cards).ok
    assert not G.judge(code + [("M", "docs/dev/other.md")], "fix", cards).ok
    assert G.judge(code + [("M", "docs/design/x.md")], "fix", cards).ok
    assert G.judge(code + [("M", "docs/features/alpha.md")], "fix", cards).ok
    v = G.judge(code, "fix\n\nDocs-Sync: n/a — bug fix only, documented behavior unchanged", cards)
    assert v.ok and v.waivers
    assert G.judge(code, "fix").ok                                   # no cards given = old behavior


def test_commit_receipts(repo, monkeypatch):
    # Red when: committing without reading the card; another session's receipt counts for this one; old receipts count after the card changed
    cards = _cards(repo)
    ch = [("M", "src/alpha/a.py")]
    assert G.unread_cards(repo, ch, cards, "s1") == ["docs/features/alpha.md"]
    RL.Receipts(repo, "s2").mark("docs/features/alpha.md")
    assert G.unread_cards(repo, ch, cards, "s1") == ["docs/features/alpha.md"]     # a given session only counts its own
    assert G.unread_cards(repo, ch, cards, "") == []                              # no session: any session counts
    assert G.unread_cards(repo, ch + [("M", "docs/features/alpha.md")], cards, "s1") == []   # this commit changed the card
    card = repo / "docs/features/alpha.md"
    card.write_text(card.read_text() + "x\n")
    assert G.unread_cards(repo, ch, cards, "") == ["docs/features/alpha.md"]
    assert G.unread_cards(repo, [("M", "tests/test_a.py")], cards, "s1") == []


def test_commit_gate_real_git_card_receipt_is_hint_only(repo, monkeypatch, tmp_path, capsys):
    # End to end: in real git, stage card-governed code + test + design doc; no receipt -> hint only, not blocked (receipts are checked only before writing);
    # red if: the commit gate blocks on a missing receipt again, or gives no hint; still hints after the receipt is recorded
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)      # the card is already in the repo; not changed by this commit
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (repo / "src/alpha/a.py").write_text("x = 2\n")
    (repo / "docs/design/x.md").write_text("design doc changed\n")
    subprocess.run(["git", "-C", str(repo), "add", "src", "tests", "docs"], check=True)
    msg = tmp_path / "msg"
    msg.write_text("feat\n")
    monkeypatch.setenv("GIDEON_SESSION", "c1")
    assert G.check(repo, msg) == 0
    assert "docs/features/alpha.md" in capsys.readouterr().out
    RL.Receipts(repo, "c1").mark("docs/features/alpha.md")
    assert G.check(repo, msg) == 0
    assert "no receipt" not in capsys.readouterr().out


def test_commit_gate_real_git_blocks_capability_without_expert(repo_cfg, tmp_path, capsys):
    # End to end: a new capability without expert -> the commit gate blocks at the ownership gate before judge() runs; adding it passes
    repo = repo_cfg
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    caps = repo / "config" / "capabilities.toml"
    base = caps.read_text()
    caps.write_text(base + '\n[[capability]]\nid = "x.new"\ntitle = "t"\nkind = "read"\nstatus = "proposed"\n')
    subprocess.run(["git", "-C", str(repo), "add", "config"], check=True)
    msg = tmp_path / "msg"
    msg.write_text("feat\n\nDocs-Sync: n/a — test item, only to verify the ownership gate\n")
    assert G.check(repo, msg) == 1
    assert "no owning expert" in capsys.readouterr().out
    caps.write_text(base + '\n[[capability]]\nid = "x.new"\nexpert = "gideon-dev"\ntitle = "t"\nkind = "read"\nstatus = "proposed"\n')
    subprocess.run(["git", "-C", str(repo), "add", "config"], check=True)
    assert G.check(repo, msg) == 0
