# -*- coding: utf-8 -*-
"""Commit hygiene (aligned with a sibling harness's commit-mine / indexclaims / block-git-stash):
paths changed by other sessions may not enter my commit; git stash is blocked. Temp repos only; the real ledger is never touched (conftest guards it)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon.dev import backlog as B
from gideon.dev import claims as CL
from gideon.dev import commitgate as G
from gideon.dev import hooks
from gideon.dev import rules as RL

ROOT = Path(__file__).resolve().parents[1]
A, Bs = "sess-aaaa", "sess-bbbb"
NOW = 1_800_000_000.0


def git(r: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                               "HOME": str(r.parent)}).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "progress.md").write_text("p\n")
    (r / "notes.md").write_text("n\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


# ---------- ledger rules ----------

def test_foreign_only_on_positive_evidence(tmp_path):
    # Red when: unclaimed paths get blocked (human terminal edits, generated files falsely blocked); or someone else's latest claim isn't blocked
    CL.claim(tmp_path, A, ["progress.md", "x.py"], now=NOW)
    CL.claim(tmp_path, Bs, ["x.py"], now=NOW + 10)                 # B changed x.py later -> x.py belongs to B
    hits = CL.foreign(tmp_path, Bs, ["progress.md", "x.py", "nobody.md"], now=NOW + 20)
    assert [(p, s) for p, s, _ in hits] == [("progress.md", A)]
    assert CL.foreign(tmp_path, A, ["x.py"], now=NOW + 20)[0][1] == Bs
    assert CL.foreign(tmp_path, "", ["progress.md"], now=NOW + 20) == []          # human in a terminal: not checked
    assert CL.foreign(tmp_path, Bs, ["progress.md"], now=NOW + CL.WINDOW_S + 1) == []   # past the window


def test_claimed_under_matches_prefix_regardless_of_session_and_respects_window(tmp_path):
    # Red when: only a specific session counts / no window (stale claims satisfy forever) / prefix matching wrong (matches another expert's dir)
    CL.claim(tmp_path, A, ["knowledge/gideon-ha/x.md"], now=NOW)
    assert CL.claimed_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 10)
    assert not CL.claimed_under(tmp_path, "knowledge/gideon-calendar/", now=NOW + 10)   # wrong prefix doesn't count
    assert not CL.claimed_under(tmp_path, "knowledge/gideon-ha/", now=NOW + CL.WINDOW_S + 1)  # past the window
    assert not CL.claimed_under(tmp_path, "knowledge/gideon-nas/")                       # never claimed at all


def test_release_if_unchanged_is_cas_and_queue_release_is_deferred(tmp_path):
    # Red when (two cases):
    # 1) release_if_unchanged deletes paths whose timestamp already changed (refreshed within the window by another
    #    session / a new write) — a real new sync must not be carried away by consuming an old snapshot.
    # 2) the snapshot saved by queue_release is only really released once post_commit reads it; if commit-msg passes but
    #    the commit never lands (e.g. git itself fails afterwards) the claim must remain, not be dropped early.
    CL.claim(tmp_path, A, ["knowledge/gideon-ha/x.md"], now=NOW)
    snap = CL.claimed_entries_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 10)
    assert snap == [("knowledge/gideon-ha/x.md", NOW)]
    CL.claim(tmp_path, Bs, ["knowledge/gideon-ha/x.md"], now=NOW + 20)   # refreshed within the window (a real new sync)
    CL.release_if_unchanged(tmp_path, snap)
    assert CL.claimed_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 20)   # not wrongly deleted by consuming the old snapshot

    git_dir = tmp_path / ".git"
    CL.queue_release(git_dir, snap)
    assert CL.claimed_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 20)   # only queued, not really released yet
    assert (git_dir / CL.PENDING_KNOWLEDGE_FILE).is_file()


def test_release_if_unchanged_also_drops_older_duplicate_claims_across_sessions(tmp_path):
    # Red when: claimed_entries_under folds claims of one path by several sessions into the max timestamp; if
    # release_if_unchanged only deletes entries "exactly equal" to that timestamp, other sessions' earlier duplicate claims
    # stay in the ledger — still within their window after this consumption, satisfying the next unrelated commit.
    CL.claim(tmp_path, A, ["knowledge/gideon-ha/x.md"], now=NOW)          # an earlier duplicate claim
    CL.claim(tmp_path, Bs, ["knowledge/gideon-ha/x.md"], now=NOW + 5)     # folding picks this one (the max)
    snap = CL.claimed_entries_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 10)
    assert snap == [("knowledge/gideon-ha/x.md", NOW + 5)]
    CL.release_if_unchanged(tmp_path, snap)
    assert not CL.claimed_under(tmp_path, "knowledge/gideon-ha/", now=NOW + 10)    # A's old duplicate must be gone too


def test_queue_release_overwrites_stale_pending_from_a_failed_attempt(tmp_path, repo):
    # Red when: commit-msg passes but git itself then fails (no real commit) and the pending snapshot stays; if the next,
    # completely unrelated commit that needs no knowledge claims doesn't overwrite / clear that stale snapshot, its
    # post-commit wrongly consumes the old claim.
    _init_specialist_repo(repo)
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    CL.claim(repo, "some-session", ["knowledge/gideon-ha/fakeha2-note.md"])
    msg1 = tmp_path / "msg1"
    msg1.write_text("tweak one" + WAIVERS)
    assert G.check(repo, msg1) == 0                   # satisfied via the claim, release queued — pretend this git commit itself failed
    git_dir = Path(subprocess.run(["git", "-C", str(repo), "rev-parse", "--git-dir"], capture_output=True,
                                  text=True, check=True).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = repo / git_dir
    assert (git_dir / CL.PENDING_KNOWLEDGE_FILE).is_file()
    git(repo, "restore", "--staged", "--worktree", "src/gideon/connectors/fakeha2.py")   # abandon the failed attempt
    # a completely unrelated change touching no expert code, committed successfully
    (repo / "progress.md").write_text("unrelated change\n")
    git(repo, "add", "-A")
    msg2 = tmp_path / "msg2"
    msg2.write_text("unrelated" + WAIVERS)
    assert G.check(repo, msg2) == 0                    # this time knowledge_sync_problems doesn't even need claims
    assert json.loads((git_dir / CL.PENDING_KNOWLEDGE_FILE).read_text()) == []   # the old snapshot was overwritten this time
    git(repo, "commit", "-q", "-F", str(msg2))
    assert CL.post_commit(repo) == 0
    assert CL.claimed_under(repo, "knowledge/gideon-ha/")   # the original claim wasn't wrongly consumed by this unrelated commit


def test_merge_commit_also_clears_stale_pending_snapshot(repo, tmp_path):
    # Red when: the MERGE_HEAD branch returns early and never touches the pending snapshot — a stale snapshot left by a
    # previous failed attempt would be released for real by this merge commit's post-commit, even though the merge
    # isn't satisfied by any knowledge claim.
    git_dir = Path(subprocess.run(["git", "-C", str(repo), "rev-parse", "--git-dir"], capture_output=True,
                                  text=True, check=True).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = repo / git_dir
    CL.queue_release(git_dir, [("knowledge/gideon-ha/stale.md", NOW)])   # simulate a snapshot left by a previous failed attempt
    (git_dir / "MERGE_HEAD").write_text("deadbeef\n")
    msg = tmp_path / "msg"
    msg.write_text("Merge branch 'x'\n")
    assert G.check(repo, msg) == 0
    assert json.loads((git_dir / CL.PENDING_KNOWLEDGE_FILE).read_text()) == []


def test_claim_ignores_outside_paths_and_bad_session(tmp_path):
    # Red when: out-of-repo paths / unrecognized session ids (with path separators) are written to the ledger -> ledger file names can be injected
    CL.claim(tmp_path, A, ["/etc/hosts", str(tmp_path / ".git/index")], now=NOW)
    CL.claim(tmp_path, "../evil", ["a.md"], now=NOW)
    assert CL.ledgers(tmp_path) == {}


def test_release_clears_landed_paths(tmp_path):
    # Red when: claims aren't cleared after commit -> another session later committing the same file is falsely blocked by a stale claim
    CL.claim(tmp_path, A, ["a.md", "b.md"], now=NOW)
    CL.release(tmp_path, ["a.md"])
    assert CL.ledgers(tmp_path) == {A: {"b.md": NOW}}
    CL.release(tmp_path, ["b.md"])
    assert not (tmp_path / CL.DIR / f"{A}.json").exists()


# ---------- commit gate (real git) ----------

def test_commit_gate_blocks_other_sessions_paths(repo, tmp_path, monkeypatch):
    # Red when: commit-msg doesn't check claims -> B's add -A sweeps A's uncommitted progress.md into its own commit
    (repo / "progress.md").write_text("written by A\n")
    (repo / "notes.md").write_text("written by B\n")
    CL.claim(repo, A, ["progress.md"])
    CL.claim(repo, Bs, ["notes.md"])
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("docs: notes\n")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", Bs)
    assert G.check(repo, msg) == 1
    git(repo, "restore", "--staged", "progress.md")              # follow the path given in the message
    assert G.check(repo, msg) == 0
    assert (repo / "progress.md").read_text() == "written by A\n"       # A's change is still in the worktree
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    git(repo, "add", "-A")
    assert G.check(repo, msg) == 0                                 # human committing in a terminal: not checked


def test_commit_gate_message_points_to_restore_staged(repo, tmp_path, monkeypatch, capsys):
    # Red when: it blocks without giving the right path / suggests stash
    (repo / "progress.md").write_text("A\n")
    CL.claim(repo, A, ["progress.md"])
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("x\n")
    monkeypatch.setenv("GIDEON_SESSION", Bs)
    assert G.check(repo, msg) == 1
    out = capsys.readouterr().out
    assert "git restore --staged progress.md" in out and A[:8] in out


def test_post_commit_hook_releases_and_is_executable(repo):
    # Red when: post-commit not installed / doesn't clear claims
    assert (ROOT / "githooks" / "post-commit").stat().st_mode & 0o111
    (repo / "progress.md").write_text("A\n")
    CL.claim(repo, A, ["progress.md", "notes.md"])
    git(repo, "commit", "-q", "-am", "x")
    assert CL.post_commit(repo) == 0
    assert list(CL.ledgers(repo)[A]) == ["notes.md"]


# ---------- recording entry points ----------

@pytest.fixture
def hrepo(tmp_path, monkeypatch):
    r = tmp_path / "h"
    r.mkdir()
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    return r


def test_write_gate_pass_claims_and_block_does_not(hrepo, monkeypatch):
    # Red when: writes allowed by the write gate aren't recorded (the commit gate has no evidence) / blocked writes are recorded (unwritten files claimed)
    monkeypatch.setattr(RL, "unread", lambda root, s, rels: [("AGENTS.md", "x")])
    assert hooks.pre_write(A, [str(hrepo / "src/x.py")])[0] == 2
    assert CL.ledgers(hrepo) == {}
    monkeypatch.setattr(RL, "unread", lambda root, s, rels: [])
    assert hooks.pre_write(A, [str(hrepo / "src/x.py")]) == (0, "")
    rc, _ = hooks.bash_pre_write(A, f"echo hi > {hrepo}/notes.md", str(hrepo))
    assert rc == 0
    assert set(CL.ledgers(hrepo)[A]) == {"src/x.py", "notes.md"}


def test_inline_code_literals_gate_but_do_not_claim(hrepo, monkeypatch):
    # Red when: paths merely "mentioned" (literals) in a python heredoc are recorded as claims -> another session committing that file later is falsely blocked
    # (seen for real: a test-editing heredoc mentioned "progress.md" and the ledger gained a progress.md entry)
    seen = []
    monkeypatch.setattr(RL, "unread", lambda root, s, rels: seen.append(list(rels)) or [])
    cmd = "python3 - <<'EOF'\nopen('src/x.py', 'w').write('progress.md')\nEOF"
    assert hooks.bash_pre_write(A, cmd, str(hrepo))[0] == 0
    assert seen and "src/x.py" in seen[0]                          # the write gate still blocks by literal
    assert CL.ledgers(hrepo) == {}                                 # but nothing is recorded


def test_backlog_command_claims_item_file(tmp_path, monkeypatch):
    # Red when: backlog files written by backlog commands aren't recorded -> a main-session backlog add swept up by a dev session's add -A isn't blocked
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", A)
    it = B.Backlog(tmp_path).add("x")
    assert f"{B.DIR}/{it.id}.toml" in CL.ledgers(tmp_path)[A]


# ---------- git stash ----------

@pytest.mark.parametrize("cmd", [
    "git stash", "git stash push -m wip", "git stash save wip", "git stash -u", "git stash push -- a.py",
    "git -C /x/y stash", "GIT_DIR=.git git stash", "cd x && git stash && git pull", "git stash -m wip",
    "git stash -- a.py", "env A=1 git stash",
])
def test_stash_blocked(cmd):
    # Red when: any stash-creating shape slips through -> other sessions' uncommitted changes in the same worktree get swept away
    why = hooks.bash_violation(cmd)
    assert "git stash" in why and "worktree" in why and "git restore" in why


@pytest.mark.parametrize("cmd", [
    "git stash list", "git stash show -p", "git stash pop", "git stash apply stash@{0}",
    "echo git stash", "git log --grep stash", "grep -n stash src/x.py",
])
def test_stash_readonly_and_recovery_allowed(cmd):
    # Red when: read-only / recovery paths (pop / apply) are blocked too — no way to restore after an incident
    assert hooks.bash_violation(cmd) == ""


def test_dash_c_does_not_hide_commit_n():
    # Red when: `git -C <dir> commit -n` misidentifies the subcommand, so a -C bypasses the dead-command gate
    assert "commit -n" in hooks.bash_violation("git -C /tmp/r commit -n -m x")
    assert hooks.bash_violation("git -C /tmp/r commit -m x") == ""


@pytest.mark.parametrize("event,payload", [
    ("codex-pre", {"tool_input": {"command": ["bash", "-lc", "git stash"]}}),
    ("qwen-pre", {"tool_name": "run_shell_command", "tool_input": {"command": "git stash push"}}),
    ("pre-bash", {"tool_input": {"command": "git stash"}, "agent_type": "gideon-dev"}),
])
def test_stash_blocked_in_all_three_clis(hrepo, monkeypatch, event, payload):
    # Red when: only Claude is blocked, Codex / Qwen sessions can still stash
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": A, **payload})))
    assert hooks.main(event) == 2


# ---------- agent call-site gate ----------

FAKE_CALLER = ('from gideon.agents.runner import AgentTask, run_agent\n\n'
              'def go():\n    return run_agent(AgentTask(name="x", prompt="y"))\n')
FAKE_ENTRY = ('[[use]]\nid = "fake-feature"\nfile = "src/gideon/connectors/fake_feature.py"\n'
             'code_part = "description of the deterministic code part"\nagent_part = "description of the one step given to the model"\n'
             'why_not_code = "reason this cannot be written as code"\noutput_check = "how code validates the model output"\n'
             'fallback = "what happens when everything fails"\n')
WAIVERS = "\nTests: n/a — placeholder test case only\nDocs-Sync: n/a — placeholder test case only\nDesign-Eval: n/a — placeholder test case only\n"


def _add_fake_caller(repo: Path) -> None:
    d = repo / "src" / "gideon" / "connectors"
    d.mkdir(parents=True)
    (d / "fake_feature.py").write_text(FAKE_CALLER)


def test_commit_gate_blocks_new_agent_use_without_trailer(repo, tmp_path):
    # Red when: new code calling run_agent passes commit-msg without asking "registered? claimed?"
    _add_fake_caller(repo)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("add fake feature" + WAIVERS)
    assert G.check(repo, msg) == 1


def test_commit_gate_unregistered_message_names_the_file(repo, tmp_path, capsys):
    _add_fake_caller(repo)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("add fake feature" + WAIVERS)
    assert G.check(repo, msg) == 1
    out = capsys.readouterr().out
    assert "src/gideon/connectors/fake_feature.py" in out and "Agent-Use" in out


def test_commit_gate_passes_with_agent_use_trailer_and_registration(repo, tmp_path):
    # Green: passes only with a complete registration (config/agent_uses.toml) + a claim in the commit message (Agent-Use: <id>)
    _add_fake_caller(repo)
    (repo / "config").mkdir()
    (repo / "config" / "agent_uses.toml").write_text(FAKE_ENTRY)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("add fake feature" + WAIVERS + "Agent-Use: fake-feature\n")
    assert G.check(repo, msg) == 0


def test_commit_gate_rejects_trailer_pointing_at_unknown_id(repo, tmp_path):
    # Red when: an Agent-Use with a nonexistent id slips through
    _add_fake_caller(repo)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("add fake feature" + WAIVERS + "Agent-Use: does-not-exist\n")
    assert G.check(repo, msg) == 1


def test_commit_gate_blocks_dropping_registration_of_live_call_site(repo, tmp_path):
    # Red when (domain sessions may delete their own registrations): a commit only deleting the registration in
    #          config/agent_uses.toml while the call site stays passes commit-msg (red only at push-time tests); or deleting the call site too is falsely blocked
    _add_fake_caller(repo)
    (repo / "config").mkdir()
    (repo / "config" / "agent_uses.toml").write_text(FAKE_ENTRY)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add fake feature")
    (repo / "config" / "agent_uses.toml").write_text("# all deleted\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("drop registration" + WAIVERS)
    assert G.check(repo, msg) == 1
    (repo / "src" / "gideon" / "connectors" / "fake_feature.py").write_text("def go():\n    return 1\n")
    git(repo, "add", "-A")
    assert G.check(repo, msg) == 0


def test_commit_gate_does_not_require_trailer_for_untouched_existing_call_site(repo, tmp_path):
    # Green: an already registered old call site; this commit only changes other files and must not need a new claim
    _add_fake_caller(repo)
    (repo / "config").mkdir()
    (repo / "config" / "agent_uses.toml").write_text(FAKE_ENTRY)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("add fake feature" + WAIVERS + "Agent-Use: fake-feature\n")
    assert G.check(repo, msg) == 0
    git(repo, "commit", "-q", "-m", "add fake feature")
    (repo / "progress.md").write_text("change something else\n")
    git(repo, "add", "-A")
    msg2 = tmp_path / "msg2"
    msg2.write_text("touch progress\n\nDocs-Sync: n/a — placeholder test case only\n")
    assert G.check(repo, msg2) == 0


# ---------- expert knowledge-sync gate (real git end to end) ----------

FAKE_CARD2 = ('+++\nid = "fakeha2"\ntitle = "t"\nsummary = "s"\nexpert = "gideon-ha"\n'
             'paths = ["src/gideon/connectors/fakeha2.py"]\ndesign = ["docs/design/fakeha2.md"]\n+++\nbody\n')
FAKE_KNOWLEDGE2 = ('+++\nslug = "fakeha2-note"\nexpert = "gideon-ha"\nkind = "fact"\ntitle = "t"\nsummary = "s"\n'
                   'verified = "2026-10-19"\n+++\nbody\n')


def _init_specialist_repo(repo: Path) -> None:
    """Real config/ (gideon-ha is a really registered mode=specialist expert) + one synthetic feature card, as the base commit."""
    shutil.copytree(ROOT / "config", repo / "config")
    (repo / "docs" / "features").mkdir(parents=True)
    (repo / "docs" / "features" / "fakeha2.md").write_text(FAKE_CARD2)
    (repo / "docs" / "design").mkdir(parents=True)
    (repo / "docs" / "design" / "fakeha2.md").write_text("design\n")
    (repo / "src" / "gideon" / "connectors").mkdir(parents=True)
    (repo / "src" / "gideon" / "connectors" / "fakeha2.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init specialist card")


def test_commit_gate_blocks_specialist_code_change_without_knowledge_sync(repo, tmp_path):
    # Red when: changing code owned by gideon-ha passes without touching its knowledge cards / feature card
    _init_specialist_repo(repo)
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 1


def test_commit_gate_blocked_message_names_expert(repo, tmp_path, capsys):
    _init_specialist_repo(repo)
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 1
    out = capsys.readouterr().out
    assert "gideon-ha" in out and "knowledge" in out


def test_commit_gate_passes_with_knowledge_card_added(repo, tmp_path):
    _init_specialist_repo(repo)
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")     # the card itself unchanged; give it a read receipt (another gate requires it)
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    (repo / "knowledge" / "gideon-ha").mkdir(parents=True)
    (repo / "knowledge" / "gideon-ha" / "fakeha2-note.md").write_text(FAKE_KNOWLEDGE2)
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 0


def test_commit_gate_passes_with_knowledge_claim_without_git_tracking(repo, tmp_path):
    # Red when: with knowledge cards' source of truth in the DB, knowledge/ is no longer tracked by git and the staged diff
    # never sees it — this gate can't rely only on staged knowledge/<expert>/ paths, or every repo would have to fake it via
    # the Knowledge: n/a escape hatch. Store.add/update records claims when writing the local cache (claims.claim); the gate must accept that ledger.
    _init_specialist_repo(repo)
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    CL.claim(repo, "some-session", ["knowledge/gideon-ha/fakeha2-note.md"])
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 0


def test_commit_gate_knowledge_claim_is_consumed_by_the_commit_it_satisfies(repo, tmp_path):
    # Red when: claims in the ledger are visible to anyone for 24 hours and aren't cleared by commits (knowledge/ isn't in
    # git; post-commit's git diff-tree can't see it) — one unrelated knowledge update could satisfy several unrelated
    # commits. check() must consume the paths used to satisfy the gate before the commit really lands.
    _init_specialist_repo(repo)
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    CL.claim(repo, "some-session", ["knowledge/gideon-ha/fakeha2-note.md"])
    msg1 = tmp_path / "msg1"
    msg1.write_text("tweak one" + WAIVERS)
    assert G.check(repo, msg1) == 0                   # first time: satisfied via the claim, passes (only a queued snapshot so far)
    git(repo, "commit", "-q", "-F", str(msg1))         # the real commit lands
    assert CL.post_commit(repo) == 0                   # githooks/post-commit: only now is the claim really consumed
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 3\n")
    git(repo, "add", "-A")
    msg2 = tmp_path / "msg2"
    msg2.write_text("tweak two" + WAIVERS)
    assert G.check(repo, msg2) == 1                    # second time: the same claim was used by the previous commit; must block


def test_commit_gate_passes_with_feature_card_touched(repo, tmp_path):
    _init_specialist_repo(repo)
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    (repo / "docs/features/fakeha2.md").write_text(FAKE_CARD2 + "one more line\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 0


def test_commit_gate_passes_with_knowledge_waiver(repo, tmp_path):
    _init_specialist_repo(repo)
    RL.Receipts(repo, "any").mark("docs/features/fakeha2.md")     # the card itself unchanged; give it a read receipt (another gate requires it)
    (repo / "src/gideon/connectors/fakeha2.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS + "Knowledge: n/a — placeholder test case only\n")
    assert G.check(repo, msg) == 0


def test_commit_gate_ignores_non_specialist_expert_code(repo, tmp_path):
    # Code changes owned by gideon-dev (mode=development) must not be blocked by this gate — its closeout isn't via knowledge cards
    shutil.copytree(ROOT / "config", repo / "config")
    (repo / "docs" / "features").mkdir(parents=True)
    (repo / "docs" / "features" / "fakedev.md").write_text(
        '+++\nid = "fakedev"\ntitle = "t"\nsummary = "s"\nexpert = "gideon-dev"\n'
        'paths = ["src/gideon/dev/fakedev.py"]\ndesign = ["docs/design/fakedev.md"]\n+++\nbody\n')
    (repo / "docs" / "design").mkdir(parents=True)
    (repo / "docs" / "design" / "fakedev.md").write_text("design\n")
    (repo / "src" / "gideon" / "dev").mkdir(parents=True)
    (repo / "src" / "gideon" / "dev" / "fakedev.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init dev card")
    RL.Receipts(repo, "any").mark("docs/features/fakedev.md")     # the card itself unchanged; give it a read receipt (another gate requires it)
    (repo / "src/gideon/dev/fakedev.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("tweak" + WAIVERS)
    assert G.check(repo, msg) == 0
