# -*- coding: utf-8 -*-
"""dev-review: saved adversarial review verdicts decide "reviewed or not" by content blob sha; commit-time debt recording never blocks and never duplicates items.
Temp repos only; the real repo's backlog DB is untouched (file mode)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gideon.agents.base import AgentResult, Attempt
from gideon.dev import backlog as B
from gideon.dev import commitgate as G
from gideon.dev import review as RV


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
    (r / "src").mkdir()
    (r / "src" / "x.py").write_text("x = 1\n")
    (r / "tests").mkdir()
    (r / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


def fake_result(ok, backend="codex", data=None, attempts=None):
    return AgentResult(ok=ok, backend=backend, data=data, attempts=attempts or [])


# ---------------------------------------------------------------- blob parsing / code filtering

def test_staged_blobs_tracks_deletions_by_old_content(repo):
    # Red when: deleting a code file is treated as "nothing to review" and skipped — deleting code can be wrong too (e.g.
    # removing a check); the diff shows the deleted content, so it deserves a trackable key
    (repo / "src" / "gone.py").write_text("gone = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "gone")
    old_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD:src/gone.py"],
                             capture_output=True, text=True, check=True).stdout.strip()
    git(repo, "rm", "-q", "src/gone.py")
    blobs = RV.staged_blobs(repo)
    assert "src/gone.py" in blobs                                      # the key is the content before deletion, not "missing"
    assert old_sha.startswith(blobs["src/gone.py"].rsplit(":", 1)[-1])  # --raw gives an abbreviated sha, a prefix of the full one


def test_mode_only_change_is_not_treated_as_unchanged(repo):
    # Red when: chmod +x doesn't change the blob sha; comparing sha only would treat it as "same as reviewed"
    (repo / "bin").mkdir()
    script = repo / "bin" / "run"
    script.write_text("#!/bin/sh\necho hi\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add script")
    blobs_before = RV.code_blobs(RV.branch_blobs(repo, "HEAD~1"))
    RV.save_record(repo, blobs_before, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    script.chmod(0o755)
    git(repo, "add", "-A")
    assert RV.staged_debt(repo) == ["bin/run"]                 # content unchanged but mode changed: must not count as reviewed


def test_rename_out_of_code_path_still_tracked_as_debt(repo):
    # Red when: renaming a code file verbatim to a non-code path (e.g. into docs/ as an attachment) and looking only at the
    # new path makes it vanish — neither reviewed nor recorded as debt, effectively deleting code around the mechanism
    git(repo, "mv", "src/x.py", "notes.txt")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    assert "src/x.py" in blobs and "notes.txt" not in blobs    # the old path (formerly code) is recorded; the new path isn't code
    assert RV.staged_debt(repo) == ["src/x.py"]


def test_code_blobs_excludes_touched_test_files(repo):
    # Files under tests/ never match CODE_RE anyway (only src/ services/ bin/ githooks/); what TEST_RE really excludes is
    # `services/<svc>/test_*.py` — it matches CODE_RE's `services/.+\.py` and would otherwise be recorded as code debt
    (repo / "src" / "x.py").write_text("x = 9\n")
    (repo / "services" / "foo").mkdir(parents=True)
    (repo / "services" / "foo" / "bar.py").write_text("bar = 1\n")
    (repo / "services" / "foo" / "test_bar.py").write_text("def test_bar():\n    assert True\n")
    git(repo, "add", "-A")
    code = RV.code_blobs(RV.staged_blobs(repo))
    assert set(code) == {"src/x.py", "services/foo/bar.py"}   # services/foo/test_bar.py excluded by TEST_RE


# ---------------------------------------------------------------- saved records / coverage

def test_unreviewed_then_covered_after_save_record(repo):
    # Red when: the same content still counts as unreviewed after save_record / changed content still counts as reviewed (the sha must change)
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    assert RV.staged_debt(repo) == ["src/x.py"]
    RV.save_record(repo, blobs, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    assert RV.staged_debt(repo) == []
    (repo / "src" / "x.py").write_text("x = 3\n")        # content changed again: the old record's sha no longer matches
    git(repo, "add", "-A")
    assert RV.staged_debt(repo) == ["src/x.py"]


def test_save_record_same_scope_overwrites_not_duplicates(repo):
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    p1 = RV.save_record(repo, blobs, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    p2 = RV.save_record(repo, blobs, RV.Verdict(True, backend="claude", findings=[{"file": "src/x.py"}], detail="concerns"))
    assert p1 == p2 and len(list((repo / RV.REVIEW_DIR).glob("*.json"))) == 1
    assert json.loads(p2.read_text())["backend"] == "claude"


def test_reviewed_shas_skips_non_dict_record_without_crashing(repo):
    # Red when: valid JSON whose top level isn't an object (e.g. hand-broken into an array) makes body.get(...) crash, propagating
    # from staged_debt through commit-msg — turning the non-blocking debt mechanism into a real commit block
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    RV.save_record(repo, blobs, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    (repo / RV.REVIEW_DIR / "bad.json").write_text(json.dumps([1, 2, 3]))   # top level is an array, not an object
    assert RV.staged_debt(repo) == []                                      # no crash, and the real record still counts


# ---------------------------------------------------------------- run()

def test_run_no_code_changes_skips_agent(repo):
    # Red when: run_agent is called with no code changes (a wasted model call, possibly saving an empty-digest record)
    (repo / "README.md").write_text("x\n")
    git(repo, "add", "-A")

    def boom(task, chain=None):
        raise AssertionError("must not call run_agent: no code changes")
    v, p = RV.run(repo, run_agent_fn=boom)
    assert v.ok and v.detail == "no code changes to review" and p is None


def test_run_success_persists_record_with_findings(repo):
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    findings = [{"file": "src/x.py", "summary": "possible edge case", "severity": "medium"}]
    res = fake_result(True, backend="codex", data={"verdict": "concerns", "findings": findings})
    v, p = RV.run(repo, run_agent_fn=lambda task, chain=None: res)
    assert v.ok and v.backend == "codex" and v.findings == findings and p is not None
    assert RV.staged_debt(repo) == []                         # reviewed (whatever the verdict) means covered


def test_run_pure_deletion_still_reviewed(repo):
    # Red when: run() treats deleting a code file as "no code changes" and skips the model — deleting code can be wrong
    # too (e.g. removing a check); the diff shows it, so it should be reviewed.
    git(repo, "rm", "-q", "src/x.py")
    seen = {}

    def capture(task, chain=None):
        seen["prompt"] = task.prompt
        return fake_result(True, data={"verdict": "concerns", "findings": [{"file": "src/x.py", "severity": "low"}]})
    v, p = RV.run(repo, run_agent_fn=capture)
    assert v.ok and seen and "-x = 1" in seen["prompt"]        # deleted content is visible in the diff
    assert p is not None                                        # the pre-deletion content is recorded as covered (key = pre-deletion mode:sha)
    assert RV.staged_debt(repo) == []


def test_run_truncated_diff_does_not_count_as_covered(repo, monkeypatch):
    # Red when: a truncated diff (the model didn't see everything) still records its files as reviewed — the next commit should still report debt
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 10)
    (repo / "src" / "x.py").write_text("x = 2222222222222222222\n")
    git(repo, "add", "-A")
    res = fake_result(True, backend="codex", data={"verdict": "pass", "findings": []})
    v, p = RV.run(repo, run_agent_fn=lambda task, chain=None: res)
    assert v.ok and "truncated" in v.detail
    assert p is not None and json.loads(p.read_text())["truncated"] is True
    assert RV.staged_debt(repo) == ["src/x.py"]                 # not treated as covered; debt still recorded


def test_run_rejects_malformed_findings_as_unreviewed(repo):
    # Red when: the model returns findings as a string / a list mixing non-dicts and it's quietly degraded to an empty list
    # and saved as "reviewed, no problems" — real debt wiped by one malformed output; the right behavior is to distrust the
    # whole run: nothing saved, v.ok=False, debt kept, treated like all three tiers failing
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    res = fake_result(True, data={"verdict": "concerns", "findings": "all problems"})
    v, p = RV.run(repo, run_agent_fn=lambda task, chain=None: res)
    assert not v.ok and p is None and "malformed" in v.detail
    assert RV.staged_debt(repo) == ["src/x.py"]

    res2 = fake_result(True, data={"verdict": "concerns", "findings": [{"file": "src/x.py"}, "bad element", 42]})
    v2, p2 = RV.run(repo, run_agent_fn=lambda task, chain=None: res2)
    assert not v2.ok and p2 is None
    assert RV.staged_debt(repo) == ["src/x.py"]


def test_record_debt_swallows_backlogdb_error(repo, monkeypatch):
    # Red when: record_debt only catches BacklogError, so backlogdb.DbError from Backlog() / items() propagates through commit-msg
    from gideon.dev import backlog as B
    from gideon.dev import backlogdb as BD

    class Boom(B.Backlog):
        def items(self):
            raise BD.Unreachable("pretend the DB is unreachable")
    monkeypatch.setattr(B, "Backlog", Boom)
    msg = RV.record_debt(repo, ["src/x.py"])
    assert "not recorded" in msg and "commit unaffected" in msg


def test_run_all_backends_failed_does_not_persist(repo, monkeypatch):
    # all three tiers failing pushes to Alex; the stub catches it, or a real ssh would send Bark (blocked by the test seal, bl-0123e721).
    import gideon.dev.relay as RL
    pushed = []
    monkeypatch.setattr(RL, "push_passive", lambda title, body, category="dev.session": pushed.append(title) or "")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    res = fake_result(False, backend="", attempts=[Attempt("claude", "rate_limited", "rate limited")])
    v, p = RV.run(repo, run_agent_fn=lambda task, chain=None: res)
    assert not v.ok and p is None and "all three tiers failed to review" in v.detail
    assert RV.staged_debt(repo) == ["src/x.py"]               # not really reviewed; debt remains
    assert pushed == ["dev-review: all tiers unavailable"] and "pushed to the owner" in v.detail


def test_run_prompt_includes_diff_scope_and_task_reads_repo():
    seen = {}

    def capture(task, chain=None):
        seen["prompt"] = task.prompt
        seen["tools"] = task.tools
        seen["cwd"] = task.cwd
        return fake_result(True, data={"verdict": "pass", "findings": []})
    # branch-diff path (no staged changes): exercise run()'s branch blob logic to cover the scope text
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        git(r, "init", "-q", "-b", "main")
        (r / "src").mkdir()
        (r / "src" / "x.py").write_text("x = 1\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "init")
        git(r, "checkout", "-q", "-b", "feat")
        (r / "src" / "x.py").write_text("x = 2\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "feat")
        v, p = RV.run(r, base="main", run_agent_fn=capture)
    assert v.ok and p is not None
    assert "x = 2" in seen["prompt"] and seen["tools"] == "read"


def test_run_prompt_excludes_non_code_files_in_same_batch(repo):
    # Red when (safety.secrets-stay-on-host): code and non-code files (a credential sample standing in for sensitive
    # content) change together in the index; without limiting the diff body by path, the non-code content goes into the
    # prompt sent to external Codex / Claude — with real keys / .env mixed in, secrets leave the host.
    (repo / "src" / "x.py").write_text("x = 2\n")
    secret_path = repo / "credentials.env"
    secret_path.write_text("API_TOKEN=sk-" "super-secret-value-should-not-leave-host\n")
    git(repo, "add", "-A")
    seen = {}

    def capture(task, chain=None):
        seen["prompt"] = task.prompt
        return fake_result(True, data={"verdict": "pass", "findings": []})
    v, p = RV.run(repo, run_agent_fn=capture)
    assert v.ok and p is not None
    assert "x = 2" in seen["prompt"]
    assert "sk-" "super-secret-value-should-not-leave-host" not in seen["prompt"]
    assert "credentials.env" not in seen["prompt"]


# ---------------------------------------------------------------- review debt (record_debt)

def test_record_debt_noop_on_empty():
    assert RV.record_debt(Path("/nonexistent"), []) == ""


def test_current_branch_survives_unborn_head(tmp_path):
    # Red when: before the first commit (unborn HEAD) current_branch uses `rev-parse --abbrev-ref` and crashes with rc 128
    # — commitgate reaches here before the first commit (hit for real in tests/test_planning_tools.py::test_commit_gate_real_git)
    r = tmp_path / "unborn"
    r.mkdir()
    git(r, "init", "-q")
    assert RV.current_branch(r)                      # no crash, returns something (master/main depending on the local git default branch)


def test_record_debt_creates_then_appends_not_duplicates(repo):
    bl = B.Backlog(repo)
    msg1 = RV.record_debt(repo, ["src/x.py"])
    assert "recorded: " in msg1
    items = [i for i in bl.items() if i.title == f"{RV.DEBT_TITLE_PREFIX}main"]
    assert len(items) == 1 and items[0].kind == "chore" and items[0].priority == "P3"
    msg2 = RV.record_debt(repo, ["src/y.py"])
    assert "appended" in msg2
    items2 = [i for i in bl.items() if i.title == f"{RV.DEBT_TITLE_PREFIX}main"]
    assert len(items2) == 1                                  # no second item created
    assert "src/y.py" in items2[0].log[-1]["text"]


def test_record_debt_note_lets_content_be_recovered_after_branch_gone(repo):
    # Red when: the debt records file names only, and after dispatch verification deletes this item's branch
    # (`dispatch.cleanup`) names can't reconstruct "which content exactly" went unreviewed; notes must carry the blob
    # sha so that, as long as the content is reachable elsewhere (e.g. merged into main), `git cat-file` recovers it
    # verbatim (simulating "branch deleted": uses content committed to main, independent of the branch).
    (repo / "src" / "x.py").write_text("x = 'content to review'\n")
    git(repo, "add", "-A")
    RV.record_debt(repo, ["src/x.py"])
    note = B.Backlog(repo).items()[0].notes
    sha = note.split("src/x.py@")[1].split(":", 1)[1].split(",")[0].split(")")[0].strip()
    git(repo, "commit", "-q", "-m", "x")                        # simulate "branch merged, deletable on demand"
    out = subprocess.run(["git", "-C", str(repo), "cat-file", "-p", sha],
                         capture_output=True, text=True, check=True).stdout
    assert out == "x = 'content to review'\n"
    assert len(sha) == 40                     # red when: --raw defaults to abbreviated ids, and as the repo grows
    # the prefix may become ambiguous — it must be the full 40 chars, not "unique enough at generation time"


def test_record_debt_does_not_truncate_many_files(repo):
    # Red when: files[:10] truncation leaves no trace of paths and shas from the 11th file on — once the branch is deleted
    # their debt is lost for good, worse than "names only" (names at least stayed in the list)
    many = [f"src/f{i}.py" for i in range(15)]
    for p in many:
        (repo / p).write_text(f"# {p}\n")
    git(repo, "add", "-A")
    RV.record_debt(repo, many)
    note = B.Backlog(repo).items()[0].notes
    assert "…" not in note
    for p in many:
        assert f"{p}@" in note


# ---------------------------------------------------------------- commitgate integration (never blocks)

def test_commit_records_debt_without_blocking(repo, tmp_path):
    (repo / "src" / "x.py").write_text("x = 2\n")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert 2\n")
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("feat: x\n")
    assert G.check(repo, msg) == 0
    items = [i for i in B.Backlog(repo).items() if i.title == f"{RV.DEBT_TITLE_PREFIX}main"]
    assert len(items) == 1 and "src/x.py" in items[0].notes


def test_commit_rejected_by_other_gate_does_not_record_debt(repo, tmp_path):
    # Red when: the commit was rejected by another gate (here: no tests) yet the debt was already recorded — the commit
    # never landed, leaving a fake item pointing at a change that was never committed
    (repo / "src" / "y.py").write_text("y = 1\n")               # no matching test -> the test gate rejects
    git(repo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("feat: y\n")
    assert G.check(repo, msg) == 1
    assert B.Backlog(repo).items() == []                        # no debt item left behind


def test_commit_debt_check_never_blocks_on_unexpected_error(repo, tmp_path, monkeypatch):
    # Red when: review debt is advisory record-keeping and must never block — but any unexpected exception inside it (bad
    # files, broken config, git subprocess failures…) used to propagate through commit-msg, turning "never blocks" into "blocks"
    (repo / "src" / "x.py").write_text("x = 2\n")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert 2\n")
    git(repo, "add", "-A")
    monkeypatch.setattr(RV, "staged_debt", lambda root: (_ for _ in ()).throw(RuntimeError("pretend it blew up")))
    msg = tmp_path / "msg"
    msg.write_text("feat: x\n")
    assert G.check(repo, msg) == 0                              # not blocked by this surprise


def test_reviewed_shas_skips_non_utf8_record_without_crashing(repo):
    # Red when: a record file that isn't valid UTF-8 (disk corruption / hand-broken) makes read_text raise UnicodeDecodeError,
    # which catching only JSONDecodeError missed, propagating to commit-msg the same way
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    RV.save_record(repo, blobs, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    (repo / RV.REVIEW_DIR / "bad-utf8.json").write_bytes(b"\xff\xfe\x00\x01not json")
    assert RV.staged_debt(repo) == []                           # no crash, and the real record still counts


def test_commit_no_debt_message_when_already_reviewed(repo, tmp_path, capsys):
    (repo / "src" / "x.py").write_text("x = 2\n")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert 2\n")
    git(repo, "add", "-A")
    blobs = RV.code_blobs(RV.staged_blobs(repo))
    RV.save_record(repo, blobs, RV.Verdict(True, backend="codex", findings=[], detail="pass"))
    msg = tmp_path / "msg"
    msg.write_text("feat: x\n")
    assert G.check(repo, msg) == 0
    out = capsys.readouterr().out
    assert "review-debt" not in out
    assert B.Backlog(repo).items() == []


# ---------------------------------------------------------------- severity-based release

def _staged_change(repo, text="x = 2\n"):
    (repo / "src" / "x.py").write_text(text)
    git(repo, "add", "-A")


def test_finding_without_severity_is_format_failure(repo):
    _staged_change(repo)
    res = fake_result(True, data={"verdict": "concerns", "findings": [{"file": "src/x.py", "summary": "x"}]})
    v, p = RV.run(repo, run_agent_fn=lambda task, chain=None: res)
    assert not v.ok and p is None and "severity" in v.detail


def test_high_finding_blocks_done_until_clean_rereview(repo, monkeypatch):
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    _staged_change(repo)
    high = [{"file": "src/x.py", "summary": "boom", "severity": "HIGH"}]
    v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    assert v.ok
    assert "unfixed high/medium" in RV.gate_problem(repo)          # fake review returns high -> done refused
    _staged_change(repo, "x = 3\n")                                # fixed but not re-reviewed: still refused
    assert RV.gate_problem(repo)
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "pass", "findings": []}))
    assert RV.gate_problem(repo)                                   # an empty staged partial re-review can't clear old blockers
    git(repo, "commit", "-q", "-m", "fix")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    low = [{"file": "src/x.py", "summary": "minor", "severity": "low"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": low}))
    assert RV.gate_problem(repo) == ""                             # only low left after re-review -> released


def test_low_findings_recorded_as_debt_not_blocking(repo):
    _staged_change(repo)
    low = [{"file": "src/x.py", "summary": "small nit", "severity": "low"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": low}))
    assert RV.gate_problem(repo) == ""
    titles = [it.title for it in B.Backlog(repo).items()]
    assert any(t.startswith(RV.DEBT_TITLE_PREFIX) for t in titles)


def test_truncated_or_staged_rereview_never_clears_blockers(repo, monkeypatch):
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    RV.update_state(repo, {"src/a.py": "1:a"}, [{"file": "src/a.py", "summary": "s", "severity": "high"}])
    RV.update_state(repo, {"src/a.py": "1:b"}, [], full=False)
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/z.py": "1:b"}, [], full=True)      # whole-branch re-review: files reverted out of the diff are void too
    assert RV.gate_problem(repo) == ""


def test_explicit_base_later_than_blocker_base_keeps_it(repo, monkeypatch):
    # Red when: a base later than the blocker's review base (only the later part reviewed) also clears it
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    init = git(repo, "rev-parse", "HEAD").strip()
    RV.update_state(repo, {"src/x.py": "1:a"}, [{"file": "src/x.py", "summary": "s", "severity": "high"}], base=init)
    for v in (5, 6):
        (repo / "src" / "x.py").write_text(f"x = {v}\n")
        git(repo, "commit", "-qam", f"c{v}")
    RV.run(repo, base="HEAD~1", run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "pass", "findings": []}))
    assert RV.gate_problem(repo)


def test_partial_rereview_keeps_other_files_blockers(repo, monkeypatch):
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    RV.update_state(repo, {"src/a.py": "1:a"}, [{"file": "src/a.py", "summary": "s", "severity": "medium"}])
    RV.update_state(repo, {"src/b.py": "1:b"}, [], full=False)
    assert RV.gate_problem(repo)


def test_all_tiers_unavailable_does_not_block_but_marks_unreviewed(repo, monkeypatch):
    pushed = []
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda title, body, category="dev.session": pushed.append(category) or "")
    _staged_change(repo)
    res = fake_result(False, backend="", attempts=[Attempt("claude", "rate_limited", "rate limited")])
    v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: res)
    assert not v.ok and "unreviewed" in v.detail and pushed == ["dev.session"]
    assert RV.gate_problem(repo) == ""
    assert any(it.title.startswith(RV.DEBT_TITLE_PREFIX) for it in B.Backlog(repo).items())


def test_invalid_verdict_does_not_clear_blockers(repo, monkeypatch):
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    RV.update_state(repo, {"src/x.py": "1:a"}, [{"file": "src/x.py", "summary": "s", "severity": "high"}])
    _staged_change(repo)
    v, p = RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "error", "findings": []}))
    assert not v.ok and p is None and RV.gate_problem(repo)


def test_review_task_chain_has_no_qwen_and_strong_models(repo):
    """The review chain excludes qwen; codex with a model + high reasoning; claude uses opus; the record stores the model name.
    Red when: chain=review_chain() / codex_model / claude_model are removed, falling back to sonnet."""
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    seen = {}

    def capture(task, chain=None):
        seen["task"], seen["chain"] = task, chain
        return fake_result(True, backend="claude", data={"verdict": "pass", "findings": []})
    v, p = RV.run(repo, run_agent_fn=capture)
    assert seen["chain"] == ("codex", "claude", "agy") and "qwen" not in seen["chain"]     # bl-55185dbf: code review always codex → claude → agy (engine_prefs [dev_review])
    t = seen["task"]
    assert t.tier == "review" and t.codex_model == "" and t.claude_model == ""       # model names come from the tier table
    assert "opus" in v.model and json.loads(p.read_text())["model"] == v.model


# ---------------------------------------------------------------- clearing old blockers after pushing to main
# Each blocker records its base at creation; non-staged untruncated re-reviews clear only covered ones (`covered`); default start `default_base`.

def _landed_branch(repo, commits=2):
    """Branch feat off main, make `commits` code commits, then move origin/main to feat's head (= branch pushed to main). Returns the branch point sha."""
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "feat")
    for i in range(commits):
        (repo / "src" / "x.py").write_text(f"x = {10 + i}\n")
        git(repo, "commit", "-qam", f"c{i}")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return start


def _seed(repo, base, file="src/x.py", legacy=False):
    blk = {"file": file, "summary": "old round", "severity": "high"}
    if not legacy:
        blk["base"] = base
    RV._write_state(repo, {"blockers": [blk]})
    assert RV.gate_problem(repo)


def _pass(t, chain=None):
    return fake_result(True, data={"verdict": "pass", "findings": []})


@pytest.fixture
def nodebt(monkeypatch):
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)


def test_landed_branch_base_at_start_clears_blockers(repo, nodebt):
    # Red when: an explicit --base is always treated as partial — after pushing to main, a passing --base <branch point> re-review can't clear old blockers
    start = _landed_branch(repo)
    _seed(repo, start)
    v, _ = RV.run(repo, base=start, run_agent_fn=_pass)
    assert v.ok and v.detail == "pass"
    assert RV.gate_problem(repo) == ""


def test_landed_branch_default_review_starts_at_branch_start(repo, nodebt):
    # Red when: after pushing to main, merge-base == HEAD, so the default mode reports "no code changes to review" without touching state
    start = _landed_branch(repo)
    assert RV.branch_start(repo) == start and RV.default_base(repo) == start
    _seed(repo, start)
    seen = []
    v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: seen.append(t.prompt) or _pass(t))
    assert v.ok and seen and f"{start}..HEAD" in seen[0]
    assert RV.gate_problem(repo) == ""


def test_legacy_blocker_without_base_uses_branch_start(repo, nodebt):
    # Red when: legacy blockers recorded without a base can never be cleared / get cleared by a partial review later than the branch point
    start = _landed_branch(repo)
    _seed(repo, "", legacy=True)
    RV.run(repo, base="HEAD~1", run_agent_fn=_pass)
    assert RV.gate_problem(repo)
    RV.run(repo, base=start, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_partially_landed_branch_later_merge_base_keeps_earlier_blockers(repo, nodebt):
    # Red when: after the first half is pushed to main, a re-review from merge-base (mid-branch)..HEAD clears blockers about
    # the first half; the default review must start from the blocker's base, and rerunning per the gate hint clears it
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "reflog", "expire", "--expire=now", "--all")                  # holds even without any reflog
    (repo / "src" / "x.py").write_text("x = 1\ny = 1\n")
    git(repo, "commit", "-qam", "first")
    _seed(repo, start)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")           # first half pushed to main
    (repo / "src" / "x.py").write_text("x = 1\ny = 2\n")
    git(repo, "commit", "-qam", "second")
    v, _ = RV.run(repo, base="origin/main", run_agent_fn=_pass)
    assert RV.gate_problem(repo) and "some blockers still not covered" in v.detail
    assert RV.default_base(repo) == start
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_staged_blocker_cleared_by_later_branch_review(repo, nodebt):
    # Red when: a staged review's blocker has no base (or a wrong one) — branch re-reviews after commit can't cover it
    # (the staged review happens after the branch already has a commit: its base is HEAD at the time, not the branch point; --base <that commit> clears it)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 0\n")
    git(repo, "commit", "-qam", "c1")
    c1 = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("x = 1\ny = 1\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py", "summary": "staged", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    assert RV.gate_problem(repo)
    git(repo, "commit", "-qm", "fix")
    RV.run(repo, base=c1, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_file_reverted_to_earlier_content_not_hidden_by_older_base(repo, nodebt):
    # Red when: comparing "unchanged" against this run's base — a file changed after the blocker's base and then reverted to
    # earlier content is invisible in older..HEAD yet counted as covered; it must compare against the blocker's own base
    older = git(repo, "rev-parse", "HEAD").strip()                          # x = 1
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "mid")
    mid = git(repo, "rev-parse", "HEAD").strip()                            # x = 2
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "back")                                     # revert to older's content
    _seed(repo, mid)
    RV.update_state(repo, {}, [], full=True, base=older)                    # x.py isn't in older..HEAD
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=mid)
    assert RV.gate_problem(repo) == ""


def test_blocker_on_file_unchanged_since_its_base_is_void(repo, nodebt):
    # Red when: blockers whose changes were reverted (file unchanged from the blocker's base to HEAD, not in the diff) can never be cleared
    init = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "y")
    _seed(repo, init)
    RV.update_state(repo, {"src/y.py": "1:b"}, [], full=True, base=init)
    assert RV.gate_problem(repo) == ""


def test_unrelated_base_does_not_clear(repo, nodebt):
    # Red when: a base unrelated to the blocker's base (another history) still counts as covering
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "--orphan", "other")
    (repo / "src" / "x.py").write_text("x = 99\n")
    git(repo, "commit", "-qam", "orphan")
    other = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, init)
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=other)
    assert RV.gate_problem(repo)


def test_branch_start_ignores_reset_to_foreign_history(repo):
    # Red when: a reflog branch point that is no longer an ancestor of HEAD (branch reset to another history) is still used as the start
    git(repo, "checkout", "-q", "--orphan", "other")
    (repo / "src" / "x.py").write_text("x = 99\n")
    git(repo, "commit", "-qam", "orphan")
    other = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "reset", "-q", "--hard", other)
    assert RV.branch_start(repo) == ""


def test_branch_start_uses_latest_reset_to(repo):
    # Red when: only the oldest "Created from" is accepted — after dispatch reopens a same-named branch with `worktree add -B`
    # (reflog: Reset to), the default start stays at the old one
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "main moves")
    new = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-B", "feat", "main")                     # like worktree add -B: Reset to
    (repo / "src" / "x.py").write_text("x = 4\n")
    git(repo, "commit", "-qam", "work")
    assert RV.branch_start(repo) == new


def test_line_suffix_and_mode_change_not_mistaken_for_unchanged(repo, nodebt):
    # Red when: a file with a line number (src/x.py:3) is treated as a missing path and passed / only blob sha compared, ignoring chmod —
    # a file changed since the blocker's base but absent from this diff gets cleared as "change reverted"
    init = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, init, file="src/x.py:3")
    RV.update_state(repo, {}, [], full=True, base=init)
    assert RV.gate_problem(repo)
    (repo / "src" / "z.py").write_text("z = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "z")
    mid = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--chmod=+x", "src/z.py")
    git(repo, "commit", "-qm", "chmod")
    _seed(repo, mid, file="src/z.py")
    RV.update_state(repo, {}, [], full=True, base=mid)
    assert RV.gate_problem(repo)


def test_all_code_changes_reverted_clears_void_blockers_without_model(repo, nodebt):
    # Red when: with all code changes reverted, run returns "no code changes to review" without touching state —
    # stale blockers could never be cleared
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 9\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, start)
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "revert")
    calls = []
    v, path = RV.run(repo, run_agent_fn=lambda t, chain=None: calls.append(1) or _pass(t))
    assert v.ok and path is None and not calls
    assert RV.gate_problem(repo) == ""


def test_default_base_after_rebase_covers_off_history_blocker(repo, nodebt):
    # Red when: after a rebase a blocker whose base isn't on HEAD's history is ignored, and the default start picks a later merge-base that doesn't cover it
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "work")
    old_tip = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, old_tip)                                                   # like a staged review: base = HEAD at the time
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "feat")
    git(repo, "rebase", "-q", "main")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    assert not RV._is_ancestor(repo, old_tip, "HEAD")
    assert RV.default_base(repo) == start
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_deleted_file_blocker_void_and_hint_only_for_leftover_old(repo, nodebt):
    # Red when: (1) a file deleted after the blocker's base, with the deletion visible in this diff, still counts as uncovered;
    # (2) with all old blockers cleared and only new ones left, detail still says "some blockers still not covered" (misleading people into changing base)
    init = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "gone.py").write_text("g = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add gone")
    mid = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, mid, file="src/gone.py")
    git(repo, "rm", "-q", "src/gone.py")
    (repo / "src" / "x.py").write_text("x = 4\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "rm gone")
    high = [{"file": "src/x.py", "summary": "new one", "severity": "high"}]
    assert init
    v, _ = RV.run(repo, base=mid, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    blockers = RV._read_state(repo)["blockers"]
    assert [b["summary"] for b in blockers] == ["new one"]
    assert "some blockers still not covered" not in v.detail


def test_no_model_path_needs_all_code_unchanged_since_blocker_base(repo, nodebt):
    # Red when: with no code files in the diff (no model call) "unchanged means clear" is judged per file — a blocker filed
    # on a.py but triggered by b.py's change gets cleared because a.py is unchanged, while b.py's change remains
    (repo / "src" / "b.py").write_text("b = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "b")
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "b.py").write_text("b = 2\n")
    git(repo, "commit", "-qam", "b2")
    _seed(repo, start, file="src/x.py")                                    # the start..HEAD review reported it on x.py
    RV.update_state(repo, {}, [], full=True, base=start)                   # no model call: reviewed is empty
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/b.py": "1:b"}, [], full=True, base=start)  # the model reviewed start..HEAD including b.py: trust it
    assert RV.gate_problem(repo) == ""


def test_cross_file_trigger_restored_to_older_base_not_covered(repo, nodebt):
    # Red when: only the blocker's own file is checked — the problem is reported on an unchanged x.py, triggered by g.py's
    # change; g.py later reverted to a version older than the blocker's base is invisible in older..HEAD, yet the blocker is cleared
    (repo / "src" / "g.py").write_text("g = 0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "g0")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "g.py").write_text("g = 1\n")
    git(repo, "commit", "-qam", "g1")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb, file="src/x.py")
    (repo / "src" / "g.py").write_text("g = 0\n")                            # revert to older's version
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "restore g + y")
    RV.update_state(repo, {"src/y.py": "1:b"}, [], full=True, base=older)   # older..HEAD only has y.py
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/g.py": "1:b", "src/y.py": "1:b"}, [], full=True, base=xb)
    assert RV.gate_problem(repo) == ""


def test_default_base_common_ancestor_of_non_linear_candidates(repo, nodebt):
    # Red when: candidate starts on different parents of merge history (not ancestors of each other) fall back to merge-base / HEAD, not covering the blocker
    root = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "src" / "s.py").write_text("s = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "side")
    side = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 7\n")
    git(repo, "commit", "-qam", "feat")
    tip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "merge", "-q", "--no-edit", "side")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    RV._write_state(repo, {"blockers": [{"file": "src/s.py", "summary": "a", "severity": "high", "base": side},
                                        {"file": "src/x.py", "summary": "b", "severity": "high", "base": tip}]})
    assert RV.default_base(repo) == root


def test_staged_blocker_kept_until_something_committed(repo, nodebt):
    # Red when: after a staged review reports a problem the change is unstaged (left in the worktree), HEAD is still the blocker's base, and the empty default re-review clears it
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 0\n")
    git(repo, "commit", "-qam", "c1")
    (repo / "src" / "x.py").write_text("x = 1\nbad = 1\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py", "summary": "problem in the index", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    git(repo, "reset", "-q")                                               # unstage; the change stays in the worktree
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_unknown_review_range_is_an_error_not_no_changes(repo):
    # Red when: with no origin/main and no reflog branch point the default start falls back to HEAD and reports "no code changes to review" (pretending to have reviewed)
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "c")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    v, path = RV.run(repo, run_agent_fn=_pass)
    assert not v.ok and "--base" in v.detail and path is None


def test_same_finding_on_new_base_kept_separately(repo, nodebt):
    # Red when: the dedup key lacks base — the same issue reported again on a new base is dropped and disappears when the old one is cleared
    init = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "c")
    head = git(repo, "rev-parse", "HEAD").strip()
    RV.update_state(repo, {}, [{"file": "src/x.py", "summary": "the same one", "severity": "high"}], full=False, base=init)
    RV.update_state(repo, {}, [{"file": "src/x.py", "summary": "the same one", "severity": "high"}], full=False, base=head)
    assert sorted(b["base"] for b in RV._read_state(repo)["blockers"]) == sorted([init, head])


def test_landed_without_reflog_or_blockers_is_unknown_range(repo):
    # Red when: pushed to main, no reflog, no blocker: the default start falls back to a merge-base == HEAD and reports "no code changes to review"
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    v, path = RV.run(repo, run_agent_fn=_pass)
    assert not v.ok and "--base" in v.detail


def test_blocker_file_with_uncommitted_changes_not_cleared(repo, nodebt):
    # Red when: after a staged review reports a problem, that file is unstaged and only unrelated changes are committed; once HEAD moves the re-review clears it — the problem is still in the worktree
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 1\nbad = 1\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py:2", "summary": "problem in the index", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    git(repo, "reset", "-q")                                               # x.py unstaged, change left in the worktree
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "src/y.py")
    git(repo, "commit", "-qm", "unrelated")
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_defect_restored_to_older_base_version_not_covered_by_line_spans(repo, nodebt):
    # Red when: coverage judged per file only — a bad line present in older, fixed in xb, re-added in HEAD with other changes in the
    # same file: older..HEAD only shows the other change, the bad line is invisible, yet counted as covered
    body = ["a = 0"] + [f"k{i} = {i}" for i in range(20)]
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body) + "\n")
    git(repo, "commit", "-qam", "older has bad")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "xb fixes")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb)
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body[:-1] + ["k19 = 99"]) + "\n")
    git(repo, "commit", "-qam", "bad back + far change")
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=older)
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=xb)
    assert RV.gate_problem(repo) == ""


def test_staged_blocker_from_earlier_round_cleared_from_branch_start(repo, nodebt):
    # Red when (regression guard): after per-hunk coverage, staged-review blockers (base = HEAD at the time, same file committed
    # in earlier rounds) can't be cleared by a re-review from the branch start — the most common dispatch closeout path
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 1\ny = 1\n")
    git(repo, "commit", "-qam", "round1")
    (repo / "src" / "x.py").write_text("x = 1\ny = 2\nz = 3\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py", "summary": "staged", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    git(repo, "commit", "-qm", "round2 fix")
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_staged_blocker_kept_while_code_still_dirty(repo, nodebt):
    # Red when: a staged-review blocker reported on x.py, triggered by g.py; committing only an unrelated y.py with g.py left in the worktree lets the re-review of the commit range clear it
    (repo / "src" / "g.py").write_text("g = 0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "g0")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "g.py").write_text("g = 1\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py", "summary": "triggered by g", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    git(repo, "reset", "-q")
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "src/y.py")
    git(repo, "commit", "-qm", "unrelated")
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_fix_by_deleting_branch_added_lines_still_clears(repo, nodebt):
    # Red when (regression guard): pure deletion hunks are also required to show in base..HEAD — when the fix deletes lines the
    # branch added in earlier rounds, base never had them, base..HEAD can't show the deletion, and staged-review blockers could never be cleared from the branch start
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\n")
    git(repo, "commit", "-qam", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("a = 1\nbad = 1\nb = 1\nc = 1\nd = 1\nnew = 1\n")
    git(repo, "commit", "-qam", "round1")
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\nnew = 1\n")   # the fix: delete bad (between lines base already had)
    git(repo, "add", "-A")
    RV._write_state(repo, {"blockers": [{"file": "src/x.py", "summary": "bad", "severity": "high",
                                         "base": git(repo, "rev-parse", "HEAD").strip()}]})
    git(repo, "commit", "-qm", "drop bad")
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo) == ""


def test_dirty_code_worktree_clears_nothing(repo, nodebt):
    # Red when: a non-staged blocker triggered by another file whose change is still uncommitted in the worktree gets cleared by a re-review of the commit range
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, start)
    (repo / "src" / "g.py").write_text("g = 1\n")                          # uncommitted code in the worktree
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_staged_and_unstaged_same_finding_kept_separately(repo, nodebt):
    # Red when: the dedup key lacks staged — a staged finding with the same base and content is swallowed by an existing non-staged blocker, losing the staged one's extra constraint
    head = git(repo, "rev-parse", "HEAD").strip()
    f = [{"file": "src/x.py", "summary": "the same one", "severity": "high"}]
    RV.update_state(repo, {}, f, full=False, base=head)
    RV.update_state(repo, {}, f, full=False, staged=True)
    assert sorted(bool(b.get("staged")) for b in RV._read_state(repo)["blockers"]) == [False, True]


def test_untracked_code_in_new_dir_counts_as_dirty(repo):
    # Red when: git status summarizes untracked dirs as src/newdir/ by default, missing code files inside, and blockers are cleared despite a dirty worktree
    (repo / "src" / "newdir").mkdir()
    (repo / "src" / "newdir" / "n.py").write_text("n = 1\n")
    assert RV._dirty_code(repo)


def test_mode_restored_to_older_base_not_covered(repo, nodebt):
    # Red when: only content hunks are compared — a mode changed in xb and reverted to older's in HEAD, plus other content changes: older..HEAD can't show the mode change yet clears
    git(repo, "update-index", "--chmod=+x", "src/x.py")
    git(repo, "commit", "-qm", "older +x")
    older = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--chmod=-x", "src/x.py")
    git(repo, "commit", "-qm", "xb -x")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb)
    (repo / "src" / "x.py").write_text("x = 42\n")
    git(repo, "add", "-A")
    git(repo, "update-index", "--chmod=+x", "src/x.py")
    git(repo, "commit", "-qm", "+x again + content")
    git(repo, "checkout", "-q", "--", ".")
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=older)
    assert RV.gate_problem(repo)
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=xb)
    assert RV.gate_problem(repo) == ""


def test_deleted_guard_unseen_in_base_diff_is_put_in_prompt(repo, nodebt):
    # Red when: pure deletions take no part in coverage but aren't shown to the model either — older had no check, xb added one,
    # HEAD removed it and changed elsewhere in the same file: older..HEAD can't show the removal, and the blocker is cleared unreviewed
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\n")
    git(repo, "commit", "-qam", "older")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nassert_guard()\nb = 1\nc = 1\nd = 1\n")
    git(repo, "commit", "-qam", "xb adds guard")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb)
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\nc = 1\nd = 2\n")
    git(repo, "commit", "-qam", "drop guard + change d")
    assert "assert_guard()" in RV.unseen_deletions(repo, older)
    prompts = []
    RV.run(repo, base=older, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert "-assert_guard()" in prompts[0]
    assert RV.unseen_deletions(repo, xb) == ""                              # reviewing from xb: the diff shows it anyway


def test_unseen_deletions_not_filtered_by_shared_gap(repo, nodebt):
    # Red when: filtering "already shown in base..HEAD" by position — a check deleted after the blocker sharing a gap with
    # another pure deletion in base..HEAD is treated as shown and missed
    (repo / "src" / "x.py").write_text("a = 1\nold = 1\nb = 1\n")
    git(repo, "commit", "-qam", "older has old")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nold = 1\nguard()\nb = 1\n")
    git(repo, "commit", "-qam", "xb adds guard")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\n")                   # old and guard deleted together in the same gap
    git(repo, "commit", "-qam", "drop both")
    assert "guard()" in RV.unseen_deletions(repo, older)


def test_replaced_guard_line_is_put_in_prompt(repo, nodebt):
    # Red when: only pure deletion hunks are attached — after the blocker a protection line is replaced (a change hunk: one
    # line removed, one added); the new line is visible in base..HEAD but the removed protection never reaches the model
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\n")
    git(repo, "commit", "-qam", "older")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nguard()\nb = 1\n")
    git(repo, "commit", "-qam", "xb adds guard")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("a = 1\nother()\nb = 1\n")
    git(repo, "commit", "-qam", "replace guard")
    assert "-guard()" in RV.unseen_deletions(repo, older)


def test_full_revert_to_default_base_clears_later_blocker(repo, nodebt):
    # Red when: a blocker's base is later than the default start and the fix reverts code entirely to the default start —
    # base..HEAD has no code diff (no model call), covered refuses to clear because xb..HEAD changed, so the default re-review never clears it
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 9\n")
    git(repo, "commit", "-qam", "c1")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "revert all")
    v, path = RV.run(repo, run_agent_fn=_pass)
    assert v.ok and path is None and RV.gate_problem(repo) == ""


def test_head_moving_during_review_clears_nothing(repo, nodebt):
    # Red when: HEAD moves during the model call and coverage is judged against the new HEAD — unreviewed new commits count as covered, clearing old blockers
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, start)

    def agent(t, chain=None):
        (repo / "src" / "x.py").write_text("x = 6\n")
        git(repo, "commit", "-qam", "during review")
        return _pass(t)
    RV.run(repo, run_agent_fn=agent)
    assert RV.gate_problem(repo)


def test_legacy_blocker_without_reflog_never_cleared_by_explicit_base(repo, nodebt):
    # Red when: an old blocker without base or reflog takes an explicit --base as its base — any later base (here HEAD~1; the
    # problem may be in an earlier commit) clears it with one re-review (the human-confirmed path remains)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    _seed(repo, "", legacy=True)
    RV.run(repo, base="HEAD", run_agent_fn=_pass)
    assert RV.gate_problem(repo)
    RV.run(repo, base="HEAD~1", run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_staged_review_new_blocker_base_is_head_at_start(repo, nodebt):
    # Red when: staged changes get committed during a staged review and the new blocker's base is recorded as the new HEAD
    # at review end — the commit introducing the problem falls before base and later re-reviews could clear it unseen
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat")
    head0 = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("x = 1\nbad = 1\n")
    git(repo, "add", "-A")
    high = [{"file": "src/x.py", "summary": "staged", "severity": "high"}]

    def agent(t, chain=None):
        git(repo, "commit", "-qm", "committed during review")
        return fake_result(True, data={"verdict": "concerns", "findings": high})
    RV.run(repo, run_agent_fn=agent)
    assert [b["base"] for b in RV._read_state(repo)["blockers"]] == [head0]


def test_blocker_added_during_review_not_cleared(repo, nodebt):
    # Red when: update_state rereads state after the review and judges blockers added elsewhere during the review by this run's coverage — the prompt lacked their attachments
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "c")

    def agent(t, chain=None):
        _seed(repo, start)                                                 # written by someone else during the review
        return _pass(t)
    RV.run(repo, run_agent_fn=agent)
    assert RV.gate_problem(repo)


def test_unseen_deletions_git_error_clears_nothing(repo, nodebt, monkeypatch):
    # Red when: unseen_deletions silently skips git read failures; the prompt lacks the deletions, covered doesn't check deletions, and blockers are cleared anyway
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "c")
    _seed(repo, start)

    def boom(root, base, **kw):
        raise subprocess.CalledProcessError(128, "git")
    monkeypatch.setattr(RV, "unseen_deletions", boom)
    RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_no_code_path_respects_snapshot(repo, nodebt, monkeypatch):
    # Red when: the no-code-diff path clears by current state without limiting to the review-start snapshot — blockers written after the start get cleared too
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 9\n")
    git(repo, "commit", "-qam", "c1")
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "revert")
    _seed(repo, git(repo, "rev-parse", "HEAD~1").strip())
    real = RV.code_blobs
    calls = []

    def late(blobs):                                                         # one inserted after the start, before clearing
        out = real(blobs)
        if not calls:
            calls.append(1)
            st = RV._read_state(repo)
            st["blockers"].append({"file": "src/x.py", "summary": "added later", "severity": "high", "base": start})
            RV._write_state(repo, st)
        return out
    monkeypatch.setattr(RV, "code_blobs", late)
    RV.run(repo, run_agent_fn=_pass)
    assert [b["summary"] for b in RV._read_state(repo)["blockers"]] == ["added later"]


def test_unseen_deletions_follow_renames(repo, nodebt):
    # Red when: the diff is taken by new path only — a file renamed after xb with a check removed shows as a whole new file under the new path, hiding what was removed
    (repo / "src" / "x.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\ne = 1\n")
    git(repo, "commit", "-qam", "older")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nguard()\nb = 1\nc = 1\nd = 1\ne = 1\n")
    git(repo, "commit", "-qam", "xb adds guard")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "mv", "src/x.py", "src/y.py")
    (repo / "src" / "y.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\ne = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "rename + drop guard")
    assert "-guard()" in RV.unseen_deletions(repo, older)


def test_unseen_deletions_fail_closed_on_noncode_rename_and_odd_headers(repo, nodebt):
    # Red when: (1) a non-code file (credentials) renamed to a code file sends its deleted content to an external model; (2) an
    # unparsable file header (path with spaces) reuses the previous code file's state and leaks later non-code content — both must fail closed (raise; run doesn't clear blockers)
    keep = "".join(f"KEEP{i}=1\n" for i in range(20))
    (repo / "secret.env").write_text("TOKEN=abc\n" + keep)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "older")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "xb")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "mv", "secret.env", "src/s.py")
    (repo / "src" / "s.py").write_text(keep)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "rename secret to code")
    with pytest.raises(subprocess.CalledProcessError):
        RV.unseen_deletions(repo, older)
    RV.run(repo, base=older, run_agent_fn=lambda t, chain=None: (_ for _ in ()).throw(AssertionError("TOKEN")) if "TOKEN" in t.prompt else _pass(t))
    assert RV.gate_problem(repo)


def test_no_code_diff_with_unseen_deletions_goes_to_model(repo, nodebt):
    # Red when: no code diff in base..HEAD clears directly — a later blocker base added a protection, HEAD removed it back to
    # an earlier base, and removing the protection passes unseen; the model must be called with just those deletions
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 1\nguard()\n")
    git(repo, "commit", "-qam", "add guard")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "drop guard = back to start")
    prompts = []
    high = [{"file": "src/x.py", "summary": "removed a protection", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or fake_result(True, data={"verdict": "concerns", "findings": high}))
    assert prompts and "-guard()" in prompts[0]
    assert "removed a protection" in RV.gate_problem(repo)


def test_blocker_from_appended_deletions_records_also_and_reappends(repo, nodebt):
    # Red when: a new blocker reported against attached deletions records only this run's base — the next re-review from the same base no longer attaches them and clears it unseen
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nguard()\nb = 1\n")
    git(repo, "commit", "-qam", "xb adds guard")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb)
    (repo / "src" / "x.py").write_text("a = 1\nb = 2\n")
    git(repo, "commit", "-qam", "drop guard + change b")
    high = [{"file": "src/x.py", "summary": "removed a protection", "severity": "high"}]
    RV.run(repo, base=older, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    new = [b for b in RV._read_state(repo)["blockers"] if b["summary"] == "removed a protection"]
    assert new and new[0]["also"] == [xb]
    RV._write_state(repo, {"blockers": new})                                 # only this one left
    prompts = []
    RV.run(repo, base=older, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert "-guard()" in prompts[0]


def test_also_bases_must_each_be_covered(repo, nodebt):
    # Red when: covered looks only at the blocker's own base, not also — a re-review from older covers older itself, but a
    # bad line restored after xb (in also) is invisible in older..HEAD
    body = ["a = 0"] + [f"k{i} = {i}" for i in range(20)]
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body) + "\n")
    git(repo, "commit", "-qam", "older has bad")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "xb fixes")
    xb = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body[:-1] + ["k19 = 99"]) + "\n")
    git(repo, "commit", "-qam", "bad back + far change")
    RV._write_state(repo, {"blockers": [{"file": "src/x.py", "summary": "s", "severity": "high", "base": older,
                                         "also": [xb]}]})
    RV.update_state(repo, {"src/x.py": "1:b"}, [], full=True, base=older)
    assert RV.gate_problem(repo)


def test_no_code_diff_restored_defect_goes_to_model(repo, nodebt):
    # Red when: no code diff in base..HEAD and xb..HEAD only re-adds lines (a defect in base removed by xb and restored by HEAD):
    # attaching only deletions -> empty attachment -> cleared without calling the model
    (repo / "src" / "x.py").write_text("x = 1\ndefect()\n")
    git(repo, "commit", "-qam", "base has defect")
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "xb removes defect")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("x = 1\ndefect()\n")
    git(repo, "commit", "-qam", "restore defect")
    prompts = []
    RV.run(repo, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert prompts and "+defect()" in prompts[0]


def test_no_code_diff_mode_only_change_since_blocker_not_silently_cleared(repo, nodebt):
    # Red when: no code diff in base..HEAD and xb..HEAD only changes modes (no text hunks): empty attachment, treated as "nothing changed" and cleared unreviewed
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "update-index", "--chmod=+x", "src/x.py")
    git(repo, "commit", "-qm", "xb +x")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "update-index", "--chmod=-x", "src/x.py")
    git(repo, "commit", "-qm", "back to -x")
    git(repo, "checkout", "-q", "--", ".")
    assert RV._changed_since_blockers(repo, start)
    prompts = []
    RV.run(repo, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert prompts and "old mode" in prompts[0]                              # metadata was shown to the model


def test_no_code_diff_unshowable_change_since_blocker_clears_nothing(repo, nodebt, monkeypatch):
    # Red when: an empty attachment is taken as "nothing changed since the old blocker" and cleared — raw shows code changes that just can't be displayed (mode / binary etc.)
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "update-index", "--chmod=+x", "src/x.py")
    git(repo, "commit", "-qm", "xb +x")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "update-index", "--chmod=-x", "src/x.py")
    git(repo, "commit", "-qm", "back to -x")
    git(repo, "checkout", "-q", "--", ".")
    monkeypatch.setattr(RV, "unseen_deletions", lambda root, base, **kw: ("", []))
    v, _ = RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo) and "can't be shown" in v.detail


def test_no_code_diff_binary_code_change_clears_nothing(repo, nodebt):
    # Red when: on the no-code-diff path a binary code file changed after the old blocker; showing the model only "Binary files … differ" counts as reviewed and clears
    start = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", start)
    git(repo, "checkout", "-q", "-b", "feat")
    (repo / "src" / "x.py").write_bytes(b"\x00\x01binary\n")
    git(repo, "commit", "-qam", "xb binary")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "back")
    v, _ = RV.run(repo, run_agent_fn=_pass)
    assert RV.gate_problem(repo)


def test_binary_code_change_since_blocker_not_covered(repo, nodebt):
    # Red when: on the model path a binary code file changed since the blocker's base; empty _hunk_spans still counts as covered
    (repo / "src" / "b.py").write_bytes(b"\x00one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "bin")
    xb = git(repo, "rev-parse", "HEAD").strip()
    _seed(repo, xb)
    (repo / "src" / "b.py").write_bytes(b"\x00two\n")
    git(repo, "commit", "-qam", "bin2")
    RV.update_state(repo, {"src/b.py": "1:b"}, [], full=True, base=xb)
    assert RV.gate_problem(repo)


def test_unseen_deletions_ignore_unrelated_noncode_with_spaces(repo, nodebt):
    # Red when: all file headers of the whole diff are parsed first — an unrelated non-code file with spaces in its path makes parsing fail and re-reviews never clear
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("a = 1\nguard()\nb = 1\n")
    (repo / "my notes.txt").write_text("hello\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "xb")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    (repo / "src" / "x.py").write_text("a = 1\nb = 2\n")
    (repo / "my notes.txt").write_text("bye\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "edit")
    text = RV.unseen_deletions(repo, older)
    assert "-guard()" in text and "hello" not in text


def test_pure_rename_since_blocker_shown_in_regular_review(repo, nodebt):
    # Red when: regular re-reviews (with a code diff in base..HEAD) drop rename metadata — after the blocker A.py is renamed verbatim to B.py,
    # base..HEAD only shows B.py added and the model can't see A.py moved away (callers of the old path would break)
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "a.py").write_text("".join(f"v{i} = {i}\n" for i in range(10)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "xb adds a")
    _seed(repo, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "mv", "src/a.py", "src/b.py")
    git(repo, "commit", "-qm", "rename a -> b")
    text = RV.unseen_deletions(repo, older)
    assert "rename from src/a.py" in text


# ---------------------------------------------------------------- after round 3, releasing via follow-up items

def _three_rounds_with_high(repo, monkeypatch, rounds=3):
    """Staged review run `rounds` times, each reporting the same high (a valid model verdict = one round)."""
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    high = [{"file": "src/x.py", "summary": "narrow concurrency corner", "severity": "high"}]
    for n in range(rounds):
        _staged_change(repo, f"x = {10 + n}\n")
        v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
        assert v.ok


def test_rounds_count_only_successful_reviews(repo, monkeypatch):
    # Red when: run doesn't count rounds / a failed review (all three tiers failing) counts as a round
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda *a, **k: "")
    _three_rounds_with_high(repo, monkeypatch, rounds=2)
    _staged_change(repo, "x = 99\n")
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(False, backend="", attempts=[Attempt("claude", "rate_limited", "x")]))
    assert RV._rounds(RV._read_state(repo)) == 2


def test_deferred_blocker_releases_done_after_three_rounds(repo, monkeypatch):
    # Red when: gate_problem ignores deferred_to (still blocks after linking)
    _three_rounds_with_high(repo, monkeypatch)
    assert "backlog defer" in RV.gate_problem(repo)                # after 3 rounds: the refusal gives the right path
    fu = B.Backlog(repo).add("follow-up: narrow concurrency corner", kind="bug")
    got = RV.defer_blockers(repo, fu.id, "1")
    assert [b["deferred_to"] for b in got] == [fu.id]
    assert RV.gate_problem(repo) == ""
    rel, rounds = RV.released(repo)
    assert rounds == 3 and [b["deferred_to"] for b in rel] == [fu.id]


def test_undeferred_blocker_still_blocks(repo, monkeypatch):
    # Red when: linking one releases other unlinked blockers on the same branch too
    _three_rounds_with_high(repo, monkeypatch)
    RV.update_state(repo, {"src/y.py": "1:y"}, [{"file": "src/y.py", "summary": "another one", "severity": "medium"}], full=False)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "1")
    bad = RV.gate_problem(repo)
    assert "another one" in bad and "narrow concurrency corner" not in bad


def test_defer_refused_before_three_rounds(repo, monkeypatch):
    # Red when: the round threshold is removed (problems can be dumped on follow-ups in rounds 1-2)
    _three_rounds_with_high(repo, monkeypatch, rounds=2)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="after 3"):
        RV.defer_blockers(repo, fu.id, "all")
    assert RV.gate_problem(repo)


def test_deferral_needs_three_rounds_at_gate_too(repo, monkeypatch):
    # Red when: the gate checks deferred_to but not rounds (released with a link even without enough rounds)
    _three_rounds_with_high(repo, monkeypatch, rounds=2)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    st = RV._read_state(repo)
    st["blockers"][0]["deferred_to"] = fu.id
    RV._write_state(repo, st)
    assert RV.gate_problem(repo)


@pytest.mark.parametrize("fate", ["drop", "done", "missing"])
def test_deferral_void_when_followup_dropped_done_or_missing(repo, monkeypatch, fate):
    # Red when: release doesn't recheck the follow-up's status (still released after drop / done) / unreadable counts as released
    _three_rounds_with_high(repo, monkeypatch)
    bl = B.Backlog(repo)
    fu = bl.add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    assert RV.gate_problem(repo) == ""
    if fate == "drop":
        bl.transition(fu.id, "drop", "won't do")
    elif fate == "done":
        bl.transition(fu.id, "done", "fixed;实测: n/a — no real machine in tests")
    else:
        monkeypatch.setattr(RV, "_backlog_status", lambda root: (lambda i: (_ for _ in ()).throw(RuntimeError("DB is down"))))
    assert "not effective" in RV.gate_problem(repo)


def test_defer_rejects_closed_or_unknown_followup(repo, monkeypatch):
    # Red when: defer doesn't validate that the follow-up exists and is open
    _three_rounds_with_high(repo, monkeypatch)
    bl = B.Backlog(repo)
    fu = bl.add("follow-up", kind="bug")
    bl.transition(fu.id, "drop", "x")
    with pytest.raises(ValueError, match="dropped"):
        RV.defer_blockers(repo, fu.id, "1")
    with pytest.raises(ValueError, match="unreadable"):
        RV.defer_blockers(repo, "bl-00000000", "1")
    with pytest.raises(ValueError, match="out of range"):
        RV.defer_blockers(repo, bl.add("follow-up 2", kind="bug").id, "5")
    assert RV.gate_problem(repo)


def test_rereport_same_issue_keeps_deferral(repo, monkeypatch):
    # Red when: the same issue reported again in round 4 on another base loses its link in the new record and blocks again
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    git(repo, "commit", "-q", "-m", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    high = [{"file": "src/x.py", "summary": "narrow concurrency corner", "severity": "high"}]
    RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    st = RV._read_state(repo)
    # Only handed-off blockers left = this segment closes, rounds reset; the re-reported one keeps its handoff round and stays released
    assert RV._rounds(st) == 0 and [x.get("deferred_round") for x in st["blockers"]] == [3]
    assert RV.gate_problem(repo) == ""


def test_done_gate_requires_progress_and_appends_release_note(repo, monkeypatch):
    # Red when: release doesn't check that progress.md mentions the follow-up ids / doesn't write the release into evidence
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    bad, note = RV.done_gate(repo)
    assert "progress.md" in bad and fu.id in bad and note == ""
    (repo / "progress.md").write_text(f"leftovers after round 3 -> {fu.id}\n")
    bad, note = RV.done_gate(repo)
    assert bad == "" and fu.id in note and "after round 3" in note
    assert RV.done_gate(repo.parent / "nowhere")[0] == ""          # no state = no blockers, no block


def test_cli_backlog_defer_and_done_through_new_gate(repo, monkeypatch, capsys):
    # Red when: the CLI doesn't wire defer / done skips done_gate (release not written into evidence)
    from gideon import config as C
    from gideon.dev import cli
    _three_rounds_with_high(repo, monkeypatch)
    C.registry()               # warm the cache from the real registry first (backlog validate checks experts): run alone nothing has, and the temp repo root can't read it
    monkeypatch.setattr(C, "REPO_ROOT", repo)
    monkeypatch.setattr(B, "Backlog", lambda root=None, _B=B.Backlog: _B(repo))
    bl = B.Backlog()
    me, fu = bl.add("this item", kind="bug"), bl.add("follow-up", kind="bug")
    assert cli.main(["backlog", "defer", fu.id]) == 0 and "1. [high]" in capsys.readouterr().out
    assert cli.main(["backlog", "done", me.id, "--evidence", "t;实测: n/a — no real machine in tests"]) == 2
    assert cli.main(["backlog", "defer", fu.id, "--blocker", "1"]) == 0
    assert "taking over dev-review leftovers" in bl.get(fu.id).notes or any("taking over dev-review leftovers" in x.get("text", "") for x in bl.get(fu.id).log)
    (repo / "progress.md").write_text(f"## this item ({me.id})\nleftovers -> {fu.id}\n")
    monkeypatch.setattr("gideon.dev.findings.receipt_problem", lambda ev, kind, **kw: "")
    from gideon.dev import donelanded as DL         # the temp repo has no origin: the "commit landed on main" check is tested in test_donelanded.py
    monkeypatch.setattr(DL, "check", lambda root, e, **kw: DL.Result(evidence=e))
    # graph receipt criteria are tested in test_flowcheck.py; here only that the CLI is wired: a reason from it → rejected rc 2 (bl-4a1134ec)
    monkeypatch.setattr("gideon.dev.flowcheck.done_problem", lambda *a, **kw: "missing graph receipt (test)")
    assert cli.main(["backlog", "done", me.id, "--evidence", "t;实测: n/a — no real machine in tests"]) == 2
    assert "missing graph receipt (test)" in capsys.readouterr().err
    monkeypatch.setattr("gideon.dev.flowcheck.done_problem", lambda *a, **kw: "")
    assert cli.main(["backlog", "done", me.id, "--evidence", "t;实测: n/a — no real machine in tests"]) == 0
    assert fu.id in bl.get(me.id).evidence


def _concerns(findings):
    return lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": findings})


_HIGH = [{"file": "src/x.py", "summary": "narrow concurrency corner", "severity": "high"}]


def test_truncated_review_does_not_count_round(repo, monkeypatch):
    # Red when: a truncated review still adds a round (padding rounds without the model seeing everything)
    _three_rounds_with_high(repo, monkeypatch, rounds=2)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 10)
    _staged_change(repo, "x = 55\n")
    v, _ = RV.run(repo, run_agent_fn=_concerns(_HIGH))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_review_with_head_moved_does_not_count_round(repo, monkeypatch):
    # Red when: HEAD changing during review (not reviewing the current code) still adds a round
    _three_rounds_with_high(repo, monkeypatch, rounds=2)
    _staged_change(repo, "x = 56\n")

    def moving(t, chain=None):
        git(repo, "commit", "-qm", "commit during review")
        return fake_result(True, data={"verdict": "concerns", "findings": _HIGH})
    v, _ = RV.run(repo, run_agent_fn=moving)
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_review_not_covering_existing_blocker_does_not_count_round(repo, monkeypatch):
    # Red when: a staged review that neither clears nor re-reports blockers present at start (it didn't see them) still adds a round —
    # three small staged reviews elsewhere could hand old blockers off
    _three_rounds_with_high(repo, monkeypatch, rounds=1)
    for n in range(3):
        _staged_change(repo, f"x = {60 + n}\n")
        v, _ = RV.run(repo, run_agent_fn=_concerns([]))
        assert v.ok
    assert RV._rounds(RV._read_state(repo)) == 1
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="only 1 re-review rounds"):
        RV.defer_blockers(repo, fu.id, "all")


def test_rounds_reset_when_blockers_cleared(repo, monkeypatch):
    # Red when: rounds accumulate per branch forever, so after clearing all blockers the first-round blockers of new changes can be handed off
    _three_rounds_with_high(repo, monkeypatch)
    git(repo, "commit", "-qm", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    v, _ = RV.run(repo, run_agent_fn=_pass)                      # whole-segment re-review passes: old blockers cleared
    assert v.ok and RV._read_state(repo)["blockers"] == [] and RV._rounds(RV._read_state(repo)) == 0
    _staged_change(repo, "x = 70\n")
    RV.run(repo, run_agent_fn=_concerns([{"file": "src/x.py", "summary": "new task's problem", "severity": "high"}]))
    assert RV._rounds(RV._read_state(repo)) == 1
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="only 1 re-review rounds"):
        RV.defer_blockers(repo, fu.id, "all")


def test_rounds_reset_after_all_deferred_but_deferral_still_releases(repo, monkeypatch):
    # Red when: rounds don't reset after handing everything off (first-round blockers of the next segment can be handed off directly) / handed-off ones get blocked after the reset
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    _staged_change(repo, "x = 80\n")
    RV.run(repo, run_agent_fn=_concerns(_HIGH))                  # only re-report the handed-off one
    assert RV._rounds(RV._read_state(repo)) == 0
    assert RV.gate_problem(repo) == ""
    (repo / "progress.md").write_text(f"## x\n{fu.id}\n")
    assert "after round 3" in RV.done_gate(repo)[1]
    _staged_change(repo, "x = 81\n")
    RV.run(repo, run_agent_fn=_concerns(_HIGH + [{"file": "src/x.py", "summary": "next segment's problem", "severity": "high"}]))
    assert RV._rounds(RV._read_state(repo)) == 1
    with pytest.raises(ValueError, match="only 1 re-review rounds"):
        RV.defer_blockers(repo, B.Backlog(repo).add("follow-up 2", kind="bug").id, "all")
    assert "next segment's problem" in RV.gate_problem(repo) and "narrow concurrency corner" not in RV.gate_problem(repo)


def test_reset_stamps_pre_upgrade_deferral_round(repo, monkeypatch):
    # Red when: the reset doesn't back-record the handoff round for legacy handoffs (no deferred_round) -> blocked after the reset
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    st = RV._read_state(repo)
    st["blockers"][0]["deferred_to"] = fu.id                     # what legacy backlog defer wrote: no deferred_round
    RV._write_state(repo, st)
    _staged_change(repo, "x = 90\n")
    RV.run(repo, run_agent_fn=_concerns(_HIGH))
    assert RV._rounds(RV._read_state(repo)) == 0 and RV.gate_problem(repo) == ""


def test_defer_last_blocker_resets_rounds(repo, monkeypatch):
    # Red when: handing off the last one via defer doesn't reset, so a new blocker first reported in the next re-review can be handed off with the old rounds
    _three_rounds_with_high(repo, monkeypatch)
    RV.defer_blockers(repo, B.Backlog(repo).add("follow-up", kind="bug").id, "all")
    assert RV._rounds(RV._read_state(repo)) == 0
    _staged_change(repo, "x = 91\n")
    # reporting only a new problem without re-reporting the handed-off one still counts as a full round (handed-off ones need no coverage)
    RV.run(repo, run_agent_fn=_concerns([{"file": "src/x.py", "summary": "new one", "severity": "high"}]))
    assert RV._rounds(RV._read_state(repo)) == 1
    with pytest.raises(ValueError, match="only 1 re-review rounds"):
        RV.defer_blockers(repo, B.Backlog(repo).add("follow-up 2", kind="bug").id, "all")


def test_dead_deferral_can_be_relinked_after_reset(repo, monkeypatch):
    # Red when: after the linked item is done / dropped and rounds have reset, blockers handed off after full rounds can never be linked to a new item (deadlock)
    _three_rounds_with_high(repo, monkeypatch)
    bl = B.Backlog(repo)
    fu = bl.add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    bl.transition(fu.id, "drop", "won't do")
    assert "not effective" in RV.gate_problem(repo)
    fu2 = bl.add("follow-up 2", kind="bug")
    RV.defer_blockers(repo, fu2.id, "all")
    assert RV.gate_problem(repo) == ""


def test_state_updates_without_model_review_do_not_count_rounds(repo, monkeypatch):
    # Red when: update_state adds a round every time (no-code cleanups and staged appends would pad to 3 rounds and pass the buck)
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    for _ in range(4):
        RV.update_state(repo, {"src/x.py": "1:a"}, [{"file": "src/x.py", "summary": "s", "severity": "high"}], full=False)
    assert RV._rounds(RV._read_state(repo)) == 0



def test_done_gate_progress_must_mention_followup_in_this_items_section(repo, monkeypatch):
    # Red when: any section of progress.md (an old record) mentioning the follow-up id counts
    _three_rounds_with_high(repo, monkeypatch)
    bl = B.Backlog(repo)
    me, fu = bl.add("this item", kind="bug"), bl.add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    (repo / "progress.md").write_text(f"## this item ({me.id})\ndid x\n\n## an old section\nmentioned {fu.id}\n")
    assert fu.id in RV.done_gate(repo, me.id)[0]
    (repo / "progress.md").write_text(f"## this item ({me.id})\nleftovers -> {fu.id}\n")
    assert RV.done_gate(repo, me.id)[0] == ""


def test_followup_cannot_be_the_item_itself(repo, monkeypatch):
    # Red when: defer allows linking this branch's own item / done_gate doesn't block self-links (nobody takes over after done)
    bl = B.Backlog(repo)
    me = bl.add("this item", kind="bug")
    git(repo, "checkout", "-q", "-b", f"dispatch/{me.id}")
    _three_rounds_with_high(repo, monkeypatch)
    with pytest.raises(ValueError, match="is the very item this branch"):
        RV.defer_blockers(repo, me.id, "all")
    st = RV._read_state(repo)
    st["blockers"][0]["deferred_to"] = me.id
    RV._write_state(repo, st)
    (repo / "progress.md").write_text(f"## {me.id}\n→ {me.id}\n")
    assert "itself" in RV.done_gate(repo, me.id)[0]


def test_status_reads_true_source_not_stale_cache(repo, monkeypatch):
    # Red when: _backlog_status uses Backlog.get (falls back to the cache / optimistic outbox view when the DB is down)
    seen = []

    class FakeBL:
        def __init__(self, root):
            pass

        def read_back(self, i):
            seen.append(i)
            raise B.BD.DbError("unreachable")

        def get(self, i):
            return B.Item(id=i, title="t", status="open")
    monkeypatch.setattr(B, "Backlog", FakeBL)
    assert RV._backlog_status(repo)("bl-12345678") is None and seen == ["bl-12345678"]


def test_done_gate_queries_status_once(repo, monkeypatch):
    # Red when: done_gate queries gate_problem and released separately, and a state change in between "releases without recording the release"
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    (repo / "progress.md").write_text(f"## x\n{fu.id}\n")
    answers = iter(["open", "dropped"])
    bad, note = RV.done_gate(repo, status_of=lambda i: next(answers))
    assert bad == "" and fu.id in note


def test_cli_defer_note_failure_leaves_no_link(repo, monkeypatch, capsys):
    # Red when: the CLI writes the link before recording the note, so the link is effective even when the note fails
    from gideon import config as C
    from gideon.dev import cli
    _three_rounds_with_high(repo, monkeypatch)
    monkeypatch.setattr(C, "REPO_ROOT", repo)
    real = B.Backlog(repo)
    fu = real.add("follow-up", kind="bug")

    class Broken(B.Backlog):
        def transition(self, *a, **k):
            raise B.BacklogError("DB not writable")
    monkeypatch.setattr(B, "Backlog", lambda root=None: Broken(repo))
    assert cli.main(["backlog", "defer", fu.id, "--blocker", "all"]) == 2
    assert not any(b.get("deferred_to") for b in RV._read_state(repo)["blockers"])



def test_defer_rejects_when_blocker_list_changed_since_check(repo, monkeypatch):
    # Red when: really writing the link doesn't compare against the validated blockers (a re-review changed the list; the same number points elsewhere)
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    seen = RV.defer_blockers(repo, fu.id, "1", apply=False)
    st = RV._read_state(repo)
    st["blockers"].insert(0, {"file": "src/y.py", "summary": "inserted", "severity": "high", "base": "x"})
    RV._write_state(repo, st)
    with pytest.raises(ValueError, match="blocker list changed"):
        RV.defer_blockers(repo, fu.id, "1", expect=seen)
    assert not any(b.get("deferred_to") for b in RV._read_state(repo)["blockers"])


def test_cli_done_by_prefix_still_catches_self_link_and_unlanded_note(repo, monkeypatch, capsys):
    # Red when: done bypasses self-linking with a prefix id / the link is registered although the note wasn't read back (outbox only)
    from gideon import config as C
    from gideon.dev import cli
    real = B.Backlog(repo)
    me, fu = real.add("this item", kind="bug"), real.add("follow-up", kind="bug")
    _three_rounds_with_high(repo, monkeypatch)
    monkeypatch.setattr(C, "REPO_ROOT", repo)

    class NoReadBack(B.Backlog):
        def read_back(self, i):
            return None

        def get(self, i):                       # prefix resolution (the real DB uses items(); the temp repo has no config, so resolve the two directly)
            return super().get(next(x for x in (me.id, fu.id) if x.startswith(i)))
    monkeypatch.setattr(B, "Backlog", lambda root=None: NoReadBack(repo))
    monkeypatch.setattr(RV, "_backlog_status", lambda root: (lambda i: "open"))
    assert cli.main(["backlog", "defer", fu.id, "--blocker", "all"]) == 2
    assert "was not read back from the backlog DB" in capsys.readouterr().out
    assert not any(b.get("deferred_to") for b in RV._read_state(repo)["blockers"])
    st = RV._read_state(repo)
    st["blockers"][0]["deferred_to"] = me.id
    RV._write_state(repo, st)
    (repo / "progress.md").write_text(f"## {me.id}\n→ {me.id}\n")
    monkeypatch.setattr("gideon.dev.findings.receipt_problem", lambda ev, kind, **kw: "")
    assert cli.main(["backlog", "done", me.id[:7], "--evidence", "t;实测: n/a — no real machine in tests"]) == 2
    assert "itself" in capsys.readouterr().err


@pytest.mark.parametrize("exc", [KeyError("x"), TypeError("x"), B.BD.DbError("x"), OSError("x")])
def test_status_lookup_errors_never_open_the_gate(repo, monkeypatch, exc):
    # Red when: _READ_ERRS misses some unreadable exception -> it reaches gate_problem's "don't block" fallback and an unreadable linked item releases instead
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")

    def boom(i):
        raise exc
    assert "not effective" in RV.gate_problem(repo, status_of=boom)
    assert RV.done_gate(repo, status_of=boom)[0]


# ---------------------------------------------------------------- back-computing rounds for legacy state
# State written before the rounds key existed: rounds are back-computed from the count of this branch's valid review records in .rules-gate/review/.

def _key(repo, rev, path="src/x.py"):
    mode, _, sha = git(repo, "ls-tree", rev, "--", path).split("\t")[0].split(" ")
    return f"{mode}:{sha}"


def _legacy_branch(repo, records, st_ts=1000.0):
    """feat branch with two commits changing src/x.py (reflog has the branch point); save review records (name -> body, files=None
    fills the real key of HEAD~1's version) + a legacy state without a rounds key."""
    _landed_branch(repo)
    d = repo / RV.REVIEW_DIR
    d.mkdir(parents=True, exist_ok=True)
    for name, body in records.items():
        if isinstance(body, dict) and body.get("files") is None:
            body = {**body, "files": {"src/x.py": _key(repo, "HEAD~1")}}
        (d / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")
    RV._write_state(repo, {"ts": st_ts, "low": 0, "unreviewed": False, "blockers": [
        {"file": "src/x.py", "summary": "legacy leftover", "severity": "medium", "base": git(repo, "rev-parse", "HEAD~2").strip()}]})


def _rec(ts=900.0, verdict="concerns", files=None, **kw):
    return {"ts": ts, "backend": "codex", "verdict": verdict, "findings": [], "files": files, **kw}


def test_legacy_state_rounds_counted_from_review_records_and_defer_releases(repo, nodebt):
    # Red when: a legacy state without a rounds key counts as 0 rounds ("only 0 re-review rounds" seen for real)
    _legacy_branch(repo, {"a": _rec(), "b": _rec(verdict="pass"), "c": _rec(verdict="concerns (diff over the cap and truncated)")})
    assert RV._rounds(RV._read_state(repo), repo) == 3
    assert "Re-reviewed 3 rounds" in RV.gate_problem(repo)                  # the refusal gives the defer path
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    st = RV._read_state(repo)
    # the back-computed value is persisted (then everything handed off -> reset); the handoff round is recorded on the blocker
    assert "rounds" in st and st["blockers"][0]["deferred_round"] == 3
    assert RV.gate_problem(repo) == ""
    assert RV.released(repo)[1] == 3


def test_legacy_rounds_skip_unqualified_records(repo, nodebt):
    # Red when: truncated / bad verdict / not touching this branch's code / later than state / wrong shape / the state file itself counts as a round
    _legacy_branch(repo, {
        "ok1": _rec(), "ok2": _rec(),
        "trunc": _rec(truncated=True),
        "badv": _rec(verdict="weird"),
        "other": _rec(files={"src/other.py": "100644:abc"}),
        "foreign": _rec(files={"src/x.py": "100644:" + "f" * 40}),    # same path, different content reviewed on another branch
        "late": _rec(ts=2000.0),
        "nofind": {**_rec(), "findings": None},
        "list": [1, 2],
    })
    assert RV._rounds(RV._read_state(repo), repo) == 2
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="only 2 re-review rounds"):
        RV.defer_blockers(repo, fu.id, "all")
    assert "rounds" not in RV._read_state(repo)                     # refused: nothing written
    assert RV.gate_problem(repo)


def test_legacy_rounds_carried_into_next_review(repo, nodebt):
    # Red when: the first re-review after the upgrade counts rounds from 0 (the old 3 lost, only 1 left)
    _legacy_branch(repo, {"a": _rec(), "b": _rec(), "c": _rec()})
    high = [{"file": "src/x.py", "summary": "legacy leftover", "severity": "medium"}]
    v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    assert v.ok
    assert RV._read_state(repo)["rounds"] == 4


def test_rounds_key_present_is_authoritative(repo, nodebt):
    # Red when: records are counted even though a rounds key exists (old records inflate a new state's rounds)
    _legacy_branch(repo, {"a": _rec(), "b": _rec(), "c": _rec()})
    st = RV._read_state(repo)
    st["rounds"] = 1
    RV._write_state(repo, st)
    assert RV._rounds(RV._read_state(repo), repo) == 1


def test_legacy_rounds_zero_when_branch_range_unknown(repo, nodebt, monkeypatch):
    # Red when: with an undecidable branch range every record counts (fail closed = 0)
    _legacy_branch(repo, {"a": _rec(), "b": _rec(), "c": _rec()})
    monkeypatch.setattr(RV, "branch_start", lambda root: "")
    monkeypatch.setattr(RV, "default_base", lambda root: "")
    assert RV._rounds(RV._read_state(repo), repo) == 0


def test_legacy_rounds_match_any_branch_commit_or_staged_content(repo, nodebt):
    # Red when: only versions in the endpoints' diff count (rounds reviewed at intermediate commits missed) / the current index isn't recognized
    _legacy_branch(repo, {"a": _rec()})                               # HEAD~1's version (an intermediate commit)
    d = repo / RV.REVIEW_DIR
    (d / "b.json").write_text(json.dumps(_rec(files={"src/x.py": _key(repo, "HEAD")})), encoding="utf-8")
    (repo / "src" / "x.py").write_text("x = 77\n")
    git(repo, "add", "src/x.py")
    staged = RV.code_blobs(RV.staged_blobs(repo))["src/x.py"]
    (d / "c.json").write_text(json.dumps(_rec(files={"src/x.py": staged})), encoding="utf-8")
    assert RV._rounds(RV._read_state(repo), repo) == 3


def test_legacy_record_counts_only_if_every_file_is_branch_content(repo, nodebt):
    # Red when: one matching file in a record is enough (shared files reviewed on other branches + other content get counted for this branch)
    _legacy_branch(repo, {"a": _rec()})
    mixed = {"src/x.py": _key(repo, "HEAD"), "src/y.py": "100644:" + "e" * 40}
    (repo / RV.REVIEW_DIR / "b.json").write_text(json.dumps(_rec(files=mixed)), encoding="utf-8")
    assert RV._rounds(RV._read_state(repo), repo) == 1


def test_first_review_after_upgrade_same_digest_keeps_legacy_count(repo, nodebt):
    # Red when: the back-computed value isn't persisted before reviewing — this run's record shares the old record's digest, and after overwriting with a newer ts it's missed (3 rounds become 2+1)
    _legacy_branch(repo, {"a": _rec(), "b": _rec(verdict="pass")})
    start = RV.branch_start(repo)
    same = RV.code_blobs(RV.branch_blobs(repo, start))
    RV.record_path(repo, same).write_text(json.dumps(_rec(files=same)), encoding="utf-8")
    assert RV._rounds(RV._read_state(repo), repo) == 3
    # re-report the old blocker (still unfixed -> no reset); only check that the back-computed value isn't lost
    high = [{"file": "src/x.py", "summary": "legacy leftover", "severity": "medium"}]
    v, _ = RV.run(repo, run_agent_fn=lambda t, chain=None: fake_result(True, data={"verdict": "concerns", "findings": high}))
    assert v.ok and RV._read_state(repo)["rounds"] == 4


def test_legacy_rounds_count_merge_resolution_content(repo, nodebt):
    # Red when: merge conflict resolutions don't enter the branch key set / content cleanly merged from other branches counts as this branch's (needs --first-parent --cc)
    _legacy_branch(repo, {})
    git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    (repo / "src" / "x.py").write_text("x = 500\n")
    (repo / "src" / "z.py").write_text("z = 1\n")                  # a file cleanly merged from another branch: not this branch's content
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "side")
    git(repo, "checkout", "-q", "feat")
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "side"], capture_output=True)
    (repo / "src" / "x.py").write_text("x = 999\n")
    git(repo, "add", "src/x.py")
    git(repo, "commit", "-q", "-m", "merge")
    (repo / RV.REVIEW_DIR / "m.json").write_text(json.dumps(_rec(files={"src/x.py": _key(repo, "HEAD")})), encoding="utf-8")
    side = (repo / RV.REVIEW_DIR / "s.json")
    side.write_text(json.dumps(_rec(files={"src/x.py": _key(repo, "side")})), encoding="utf-8")   # the other branch's version: doesn't count
    (repo / RV.REVIEW_DIR / "z.json").write_text(json.dumps(_rec(files={"src/z.py": _key(repo, "side", "src/z.py")})), encoding="utf-8")
    assert RV._rounds(RV._read_state(repo), repo) == 1


# ---------------------------------------------------------------- locking state read-modify-write

def _race(monkeypatch, slow, fast):
    """`slow` pauses after reading state until `fast` finishes writing (at most 1s), then writes. With the lock: fast is held
    outside until slow finishes writing; without it: fast writes between slow's read and write, and slow overwrites it with a stale snapshot."""
    import threading
    real = RV._read_state
    me = threading.local()
    paused, wrote = threading.Event(), threading.Event()

    def read(root):
        st = real(root)
        if getattr(me, "slow", False) and not paused.is_set():
            paused.set()
            wrote.wait(1.0)
        return st
    monkeypatch.setattr(RV, "_read_state", read)

    def run_slow():
        me.slow = True
        slow()

    def run_fast():
        try:
            fast()
        finally:
            wrote.set()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as ex:
        f1 = ex.submit(run_slow)
        assert paused.wait(5)
        f2 = ex.submit(run_fast)
        f1.result(10)                           # an exception on either side is re-raised here as is
        f2.result(10)
    monkeypatch.setattr(RV, "_read_state", real)


def _new_medium(repo):
    RV.update_state(repo, {"src/y.py": "1:y"}, [{"file": "src/y.py", "summary": "concurrent new report", "severity": "medium"}],
                    full=False)


def test_defer_racing_review_keeps_new_blocker(repo, monkeypatch):
    # Red when: defer_blockers' read-modify-write isn't locked (new blockers written by a concurrent re-review get overwritten by a stale snapshot; the done gate misses them)
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    monkeypatch.setattr(RV, "_backlog_status", lambda root: (lambda i: "open"))
    _race(monkeypatch, lambda: RV.defer_blockers(repo, fu.id, "1"), lambda: _new_medium(repo))
    bl = RV._read_state(repo)["blockers"]
    assert any(b.get("summary") == "concurrent new report" for b in bl)
    assert any(b.get("summary") == "narrow concurrency corner" and b.get("deferred_to") == fu.id for b in bl)
    assert "concurrent new report" in RV.gate_problem(repo)


def test_review_racing_defer_keeps_deferral(repo, monkeypatch):
    # Red when: update_state's read-modify-write isn't locked (a re-review overwrites with a stale snapshot; a fresh link is lost / changed blockers revive)
    _three_rounds_with_high(repo, monkeypatch)
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    monkeypatch.setattr(RV, "_backlog_status", lambda root: (lambda i: "open"))
    _race(monkeypatch, lambda: _new_medium(repo), lambda: RV.defer_blockers(repo, fu.id, "1"))
    bl = RV._read_state(repo)["blockers"]
    assert any(b.get("summary") == "concurrent new report" for b in bl)
    assert any(b.get("summary") == "narrow concurrency corner" and b.get("deferred_to") == fu.id for b in bl)


def test_mark_unreviewed_racing_review_keeps_new_blocker(repo, monkeypatch):
    # Red when: _mark_unreviewed's read-modify-write isn't locked (the all-tiers-failed run overwrites blockers a concurrent re-review just wrote)
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda *a, **k: "")
    monkeypatch.setattr(RV, "record_debt", lambda *a, **k: "")
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    _race(monkeypatch, lambda: RV._mark_unreviewed(repo, {"src/x.py": "1:x"}, "all down"), lambda: _new_medium(repo))
    st = RV._read_state(repo)
    assert any(b.get("summary") == "concurrent new report" for b in st["blockers"])


def test_state_lock_reentrant_in_same_thread(repo):
    # Red when: the same-thread re-entry check is removed (flock is per open file description; nested opening waits on itself and deadlocks)
    import threading
    done = threading.Event()

    def nested():
        with RV.state_lock(repo), RV.state_lock(repo):
            done.set()
    t = threading.Thread(target=nested, daemon=True)
    t.start()
    t.join(3)
    assert done.is_set()


# ---------------------------------------------------------------- unreachable and unreviewable old blockers don't block round counting

def _rebased_over_foreign(repo, monkeypatch, foreign_chars=400):
    """Old blocker on branch work (base = init) -> someone's big commit lands on main -> work rebases onto it (the diff mixes it in) -> a small fix on this branch.
    Returns the big commit's sha."""
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 300)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)      # batching can't review it fully either
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "branch first version")
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "big.py").write_text("".join(f"v{i} = {i}\n" for i in range(foreign_chars // 8)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "another item's big commit already on main")
    foreign = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "main")
    RV._write_state(repo, {"ts": 1, "rounds": 2, "blockers": [
        {"file": "src/x.py", "summary": "old problem", "severity": "high", "base": init}]})
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "branch fix")
    return foreign


def test_later_base_review_counts_round_when_old_blocker_cannot_be_reviewed_whole(repo, monkeypatch):
    # Red when: someone's big commit lands after the old blocker's base, so reviewing from it is always truncated (no round),
    # and full re-reviews from later starts don't cover it (no round) -> rounds stuck at 2 forever, defer / done always refused
    foreign = _rebased_over_foreign(repo, monkeypatch)
    for n in range(2):
        v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
        assert v.ok and "truncated" not in v.detail
        assert RV._rounds(RV._read_state(repo)) == 3 + n
    assert len(RV.list_blockers(repo)) == 1                      # the old blocker is NOT cleared because of this
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_to"] == fu.id
    assert RV.gate_problem(repo) == ""


def test_later_base_review_does_not_excuse_old_blocker_reviewable_whole(repo, monkeypatch):
    # Red when (over-relaxed): reviewing from the old blocker's base isn't truncated (reviewable in full), yet a small review from a later start counts a round
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_staged_review_does_not_excuse_unreviewable_old_blocker(repo, monkeypatch):
    # Red when (over-relaxed): a staged review (no --base) pads rounds with "the old blocker is unreviewable"
    _rebased_over_foreign(repo, monkeypatch)
    _staged_change(repo, "x = 4\n")
    v, _ = RV.run(repo, run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_unreviewable_only_when_review_base_cannot_reach_blocker(repo, monkeypatch):
    # Red when: a start that reaches the blocker (base is its ancestor) but didn't clear it is exempted too — the model didn't see it / the problem remains
    foreign = _rebased_over_foreign(repo, monkeypatch)
    blk = RV._read_state(repo)["blockers"][0]
    assert RV._unreviewable(repo, foreign, blk, {}) is True
    assert RV._unreviewable(repo, blk["base"], blk, {}) is False
    assert RV._unreviewable(repo, foreign, {**blk, "base": "0" * 40}, {}) is False   # unreadable base = no exemption


def test_truncated_review_hints_later_base(repo, monkeypatch):
    # Red when: truncation doesn't count a round but the session isn't told the right path (--base a later start)
    _rebased_over_foreign(repo, monkeypatch)
    v, _ = RV.run(repo, base=git(repo, "rev-list", "--max-parents=0", "HEAD").strip(), run_agent_fn=_concerns([]))
    assert v.ok and "--base <a later start>" in v.detail and RV._rounds(RV._read_state(repo)) == 2


def test_review_later_than_segment_start_does_not_excuse(repo, monkeypatch):
    # Red when: reviewing only the last small commit (start later than the rebase onto point) pads rounds with "the old blocker is unreviewable"
    _rebased_over_foreign(repo, monkeypatch)
    assert RV.segment_start(repo) == git(repo, "rev-parse", "main").strip()
    v, _ = RV.run(repo, base="HEAD~1", run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_unreviewable_tight_base_is_blocker_base_not_merge_base_with_head(repo, monkeypatch):
    # Red when: a blocker base not on HEAD's history (an old pre-rebase commit) is measured by its common ancestor with HEAD —
    # comparing trees from the base directly is short and fully reviewable, yet it's exempted
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 300)
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "own.py").write_text("".join(f"o{i} = {i}\n" for i in range(60)))   # this branch's own big change
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "branch first version")
    old_tip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "f.py").write_text("f = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "someone else's small commit")
    foreign = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "main")
    assert subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old_tip, "HEAD"]).returncode == 1
    blk = {"file": "src/own.py", "summary": "old problem", "severity": "high", "base": old_tip}
    assert RV._unreviewable(repo, foreign, blk, {}) is False        # old_tip..HEAD differs only by one line of f.py; fully reviewable


def test_unreviewable_requires_earlier_ancestors_too_big(repo, monkeypatch):
    # Red when: only the tightest start is measured — changes cancel out in earlier ancestors (a big file added then deleted), and it's exempted although reviewing from there is complete
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 300)
    big = "".join(f"o{i} = {i}\n" for i in range(60))
    (repo / "src" / "own.py").write_text(big)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big file first")
    (repo / "src" / "own.py").unlink()
    git(repo, "commit", "-qam", "delete it")                             # start reviewing here: HEAD re-adds the big file -> big diff
    xb = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "own.py").write_text(big)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add it back")
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "x.py").write_text("x = 9\n")
    git(repo, "commit", "-qam", "this branch")
    blk = {"file": "src/x.py", "summary": "old problem", "severity": "high", "base": xb}
    assert RV._code_diff_len(repo, xb) > 300                         # measuring only the tightest start would exempt it
    assert RV._unreviewable(repo, "HEAD~1", blk, {}) is False        # from its parent (big file still there) it differs by one line


# ---------------------------------------------------------------- an ff sync with origin/main is also this segment's start

def _ff_synced_over_foreign(repo, monkeypatch, *, upstream_has_it=True):
    """Replays a real reflog shape: branch: Created from origin/main (init) -> another item's big commit lands on main ->
    `merge --ff-only` (reflog "merge …: Fast-forward") -> this branch's commits; the old blocker's base = branch start init."""
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 300)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)      # batching can't review it fully either
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "work")
    git(repo, "checkout", "-qb", "other", "main")
    (repo / "src" / "big.py").write_text("".join(f"v{i} = {i}\n" for i in range(50)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "another item's big commit")
    foreign = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", foreign if upstream_has_it else init)
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "other")
    assert git(repo, "reflog", "show", "--format=%gs", "refs/heads/work").splitlines()[0] == "merge other: Fast-forward"
    RV._write_state(repo, {"ts": 1, "rounds": 2, "blockers": [
        {"file": "src/big.py", "summary": "problem on a merged-in commit of another item", "severity": "high", "base": init}]})
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "branch fix")
    return foreign


def test_segment_start_takes_ff_merge_of_upstream(repo, monkeypatch):
    # Red when: segment_start doesn't recognize "merge …: Fast-forward" and falls back to the older Created from (branch start)
    foreign = _ff_synced_over_foreign(repo, monkeypatch)
    assert RV.segment_start(repo) == foreign


def test_ff_synced_branch_counts_round_and_defer_passes(repo, monkeypatch):
    # Red when: blockers on commits merged in by the ff sync can only be reviewed from the branch start (always truncated), and
    # the full re-review with --base <ff point> doesn't cover them (no round) -> rounds stuck at 2, defer / done always refused
    foreign = _ff_synced_over_foreign(repo, monkeypatch)
    v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert v.ok and "truncated" not in v.detail
    assert RV._rounds(RV._read_state(repo)) == 3
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_to"] == fu.id
    assert RV.gate_problem(repo) == ""


def test_ff_merge_of_non_upstream_is_not_segment_start(repo, monkeypatch):
    # Red when (over-relaxed): an ff merging non-upstream commits (another local branch) also counts as the segment start, padding rounds
    foreign = _ff_synced_over_foreign(repo, monkeypatch, upstream_has_it=False)
    assert RV.segment_start(repo) == ""
    v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_review_later_than_ff_point_does_not_excuse(repo, monkeypatch):
    # Red when (over-relaxed): a start later than the ff point (reviewing only the last small commit) pads rounds with "the old blocker is unreviewable"
    _ff_synced_over_foreign(repo, monkeypatch)
    (repo / "src" / "x.py").write_text("x = 4\n")
    git(repo, "commit", "-qam", "fix again")
    v, _ = RV.run(repo, base="HEAD~1", run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


def test_ff_after_own_commits_on_upstream_is_segment_start(repo, monkeypatch):
    # The branch's own commits land on main first, then the ff sync — the ff point still counts as the segment start
    # (empty string before meant rounds frozen forever); exemption additionally requires "unreviewable even from the blocker's own base", see the next two
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "this branch's own commit")
    git(repo, "checkout", "-qb", "other")
    (repo / "src" / "big.py").write_text("b = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream commit after this branch's commit")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "other")
    assert RV.segment_start(repo) == git(repo, "rev-parse", "other").strip()


def test_ff_after_rebase_with_own_commits_is_segment_start(repo, monkeypatch):
    # The entry before the ff is a rebase finish (onto point) that replayed this branch's commits, already on "upstream" — the ff point still counts
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "this branch's own commit")
    git(repo, "checkout", "-qb", "other", "main")
    (repo / "src" / "a.py").write_text("a = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream 1")
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "other")
    assert RV.segment_start(repo) == git(repo, "rev-parse", "other").strip()     # rebase onto still counts
    git(repo, "checkout", "-q", "other")
    git(repo, "merge", "-q", "--ff-only", "work")                                 # this branch's commits land on "upstream" first
    (repo / "src" / "b.py").write_text("b = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream 2")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "other")
    assert RV.segment_start(repo) == git(repo, "rev-parse", "other").strip()


def test_ff_without_earlier_start_is_not_segment_start(repo, monkeypatch):
    # Red when (over-relaxed): the branch has its own commits before the ff but the older reflog has no segment start (Created from
    # expired), yet the ff point is taken as the start
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "this branch's own commit")
    git(repo, "checkout", "-qb", "other")
    (repo / "src" / "big.py").write_text("b = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "other")
    git(repo, "reflog", "delete", "refs/heads/work@{2}")                           # delete Created from
    assert "Created from" not in git(repo, "reflog", "show", "--format=%gs", "refs/heads/work")
    assert RV.segment_start(repo) == ""


def test_ff_after_reset_to_unrelated_history_is_not_segment_start(repo, monkeypatch):
    # Red when: an older start (Created from A) that isn't an ancestor of the pre-ff tip (reset --hard to an unrelated
    # history in between) still counts as a valid earlier segment, making the ff point the start
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    git(repo, "checkout", "-qb", "work")
    git(repo, "checkout", "-q", "--orphan", "up")
    (repo / "src" / "u.py").write_text("u = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "unrelated history")
    git(repo, "checkout", "-q", "work")
    git(repo, "reset", "-q", "--hard", "up")                                       # "reset: moving to" isn't a start
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "this branch's own commit")
    git(repo, "checkout", "-q", "up")
    git(repo, "merge", "-q", "--ff-only", "work")
    (repo / "src" / "b.py").write_text("b = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "up")
    assert RV.segment_start(repo) == ""


def _own_pushed_then_ff_over_foreign(repo, monkeypatch, *, big_foreign=True):
    """Replays a real shape: Created from init -> this branch's own commit (pushed upstream) -> another item's big commit upstream -> ff sync ->
    this branch's fix; blocker base = init, also = its own commit, state rounds 2."""
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 2000)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)      # too many batches (needs 7 > 6)
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "work")
    (repo / "src" / "own.py").write_text("own = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "this branch's own commit")
    own = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "other")
    n = 400 if big_foreign else 1
    (repo / "src" / "big.py").write_text("".join(f"v{i} = {i}\n" for i in range(n)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "another item's big commit")
    foreign = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", foreign)
    git(repo, "checkout", "-q", "work")
    git(repo, "merge", "-q", "--ff-only", "other")
    RV._write_state(repo, {"ts": 1, "rounds": 2, "blockers": [
        {"file": "src/own.py", "summary": "problem in this item's earlier commit", "severity": "high", "base": init, "also": [own]}]})
    (repo / "src" / "x.py").write_text("x = 3\n")
    git(repo, "commit", "-qam", "branch fix")
    return foreign


def test_own_pushed_then_ff_counts_round_and_defer_passes(repo, monkeypatch):
    # Red when: the branch has its own commits before the ff -> empty segment_start -> the full review with --base <ff point>
    # doesn't count either, and reviewing from the blocker base exceeds the batch cap -> rounds stuck at 2, defer / done always refused
    foreign = _own_pushed_then_ff_over_foreign(repo, monkeypatch)
    v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert v.ok and "truncated" not in v.detail
    st = RV._read_state(repo)
    assert RV._rounds(st) == 3 and len(RV._blocking(st)) == 1     # the exemption only counts a round, doesn't clear
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_to"] == fu.id
    assert RV.gate_problem(repo) == ""


def test_own_pushed_then_ff_reviewable_blocker_not_excused(repo, monkeypatch):
    # Red when (over-relaxed): once the ff point is accepted, blockers reviewable in full from their own base (small foreign commit) are exempted to pad rounds
    foreign = _own_pushed_then_ff_over_foreign(repo, monkeypatch, big_foreign=False)
    v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert v.ok and RV._rounds(RV._read_state(repo)) == 2


# ---------------------------------------------------------------- hunks reverted to base, attached to the prompt, count as seen

def _reverted_since_also(repo):
    """Replays a real file shape: fb (review base) -> 647 changes elsewhere -> 909 (also) changes a comment -> HEAD reverts the comment to fb's version
    + another distant change; the blocker records base=fb, also=[909] (plus a staged-review blocker with base=909). fb..HEAD can't show that comment line."""
    body = [f"line{i} = {i}" for i in range(40)]
    body[20] = "except Exception as e:  # investigation crashed: fall back to Qwen, don't block the reply"
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "fb")
    fb = git(repo, "rev-parse", "HEAD").strip()
    body[2] = "line2 = 'qwen first'"
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "647")
    body[20] = "except Exception as e:  # investigation crashed: fall back to honest / the original Qwen reply, don't block the reply"
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "909")
    also = git(repo, "rev-parse", "HEAD").strip()
    body[20] = "except Exception as e:  # investigation crashed: fall back to Qwen, don't block the reply"
    body[38] = "line38 = 'unverified'"
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "46f reverts the comment + a distant change")
    RV._write_state(repo, {"ts": 1, "rounds": 2, "blockers": [
        {"file": "src/x.py", "summary": "old fb start", "severity": "medium", "base": fb, "also": [also]},
        {"file": "src/x.py", "summary": "old staged review", "severity": "high", "base": also, "staged": True}]})
    return fb, also


def test_reverted_to_base_hunk_attached_and_counts_round(repo, nodebt):
    # Red when: the comment reverted to fb's version after 909 is invisible in the --base fb diff, _covered_from is always false
    # -> old blockers never clear, the round doesn't count, defer always refused; or the reverted part counts as seen without being attached
    fb, _ = _reverted_since_also(repo)
    prompts = []
    again = [{"file": "src/x.py", "summary": "still-present problem", "severity": "medium"}]

    def agent(t, chain=None):
        prompts.append(t.prompt)
        return fake_result(True, data={"verdict": "concerns", "findings": again})
    v, _ = RV.run(repo, base=fb, run_agent_fn=agent)
    assert v.ok
    assert "-except Exception as e:  # investigation crashed: fall back to honest / the original Qwen reply, don't block the reply" in prompts[0]
    assert "+except Exception as e:  # investigation crashed: fall back to Qwen, don't block the reply" in prompts[0]
    st = RV._read_state(repo)
    assert [b["summary"] for b in st["blockers"]] == ["still-present problem"]
    assert st["rounds"] == 3
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_to"] == fu.id
    assert RV.gate_problem(repo) == ""


def test_readded_base_lines_attached_as_pure_additions(repo, nodebt):
    # Red when: xb deletes a base line and HEAD re-adds it verbatim = a pure addition hunk invisible in base..HEAD; attaching only
    # deletions leaves it out of the prompt yet it counts as seen and clears (or never clears)
    body = ["a = 0"] + [f"k{i} = {i}" for i in range(20)]
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body) + "\n")
    git(repo, "commit", "-qam", "older has bad")
    older = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("\n".join(body) + "\n")
    git(repo, "commit", "-qam", "xb fixes")
    xb = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "x.py").write_text("\n".join(["bad = 1"] + body[:-1] + ["k19 = 99"]) + "\n")
    git(repo, "commit", "-qam", "bad back + far change")
    RV._write_state(repo, {"blockers": [{"file": "src/x.py", "summary": "s", "severity": "high", "base": older,
                                         "also": [xb]}]})
    assert "+bad = 1" in RV.unseen_deletions(repo, older)
    assert "+bad = 1" not in RV.unseen_deletions(repo, xb)          # reviewing from xb: the diff shows it anyway; not attached twice
    prompts = []
    RV.run(repo, base=older, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert "+bad = 1" in prompts[0].split("after the old blocker review")[1]
    assert RV.gate_problem(repo) == ""


def test_reverted_hunk_not_counted_when_attachment_unreadable(repo, nodebt, monkeypatch):
    # Red when (over-relaxed): with an unreadable attachment (unseen_deletions raises) it still clears / counts — the reverted part never reached the model
    fb, _ = _reverted_since_also(repo)

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, "diff")
    monkeypatch.setattr(RV, "unseen_deletions", boom)
    RV.run(repo, base=fb, run_agent_fn=_pass)
    st = RV._read_state(repo)
    assert len(st["blockers"]) == 2 and st["rounds"] == 2


def test_reverted_whole_file_attached_and_cleared(repo, nodebt):
    # Red when: a whole file reverted to base after xb (absent from base..HEAD) isn't accepted even though it's in the attachment
    (repo / "src" / "y.py").write_text("y = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "y.py").write_text("y = 2\n")
    git(repo, "commit", "-qam", "xb")
    xb = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "y.py").write_text("y = 1\n")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "y reverted + x")
    RV._write_state(repo, {"blockers": [{"file": "src/y.py", "summary": "s", "severity": "high", "base": base,
                                         "also": [xb]}]})
    prompts = []
    RV.run(repo, base=base, run_agent_fn=lambda t, chain=None: prompts.append(t.prompt) or _pass(t))
    assert "-y = 2" in prompts[0] and RV.gate_problem(repo) == ""


# ---------------------------------------------------------------- over the cap: full review in batches by file

def _lines_of(text):
    return [ln for ln in text.split("\n") if ln and ln != RV._CONT and ln != RV._EXTRA_HEAD]


def test_split_batches_by_file_keeps_every_line_and_limit():
    # Red when: batching drops lines / a batch exceeds the cap / two files that fit separately are split at line level
    f1 = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n" + "".join(f"+a{i}\n" for i in range(20))
    f2 = "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1 @@\n" + "".join(f"+b{i}\n" for i in range(20))
    out = RV.split_batches(f1 + f2, [], limit=200, max_batches=9)
    assert out is not None and len(out) == 2
    assert all(len(b) <= 200 for b in out)
    assert out[0].startswith("diff --git a/src/a.py") and out[1].startswith("diff --git a/src/b.py")
    assert _lines_of("\n".join(out)) == _lines_of(f1 + f2)


def test_split_batches_big_file_by_hunk_then_by_line():
    # Red when: an oversized single file isn't split (whole run truncated) / continuation chunks lack file and hunk headers (the model can't tell where) / lines dropped / over the cap
    hdr = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
    h1 = "@@ -1,2 +1,2 @@\n" + "".join(f"+h1_{i}\n" for i in range(8))
    h2 = "@@ -50 +50,40 @@\n" + "".join(f"+h2_line_{i}\n" for i in range(40))      # a single hunk over the cap
    out = RV.split_batches(hdr + h1 + h2, [], limit=260, max_batches=20)
    assert out is not None and len(out) >= 3 and all(len(b) <= 260 for b in out)
    assert all(b.startswith("diff --git a/src/a.py") for b in out)
    assert all(RV._CONT in b for b in out[1:])
    assert all("@@ -50 +50,40 @@" in b for b in out if "h2_line_" in b)
    got = [ln for ln in _lines_of("\n".join(out)) if ln.startswith("+h")]
    assert got == [ln for ln in (h1 + h2).split("\n") if ln.startswith("+h")]


def test_split_batches_fails_closed():
    # Red when: a single line over the cap / more than the max batches is hard-cut or silently dropped and still counted as a full review
    long_line = "diff --git a/src/a.py b/src/a.py\n@@ -1 +1 @@\n+" + "x" * 500 + "\n"
    assert RV.split_batches(long_line, [], limit=200, max_batches=9) is None
    many = "".join(f"diff --git a/src/f{i}.py b/src/f{i}.py\n@@ -1 +1 @@\n+{'y' * 150}\n" for i in range(5))
    assert RV.split_batches(many, [], limit=200, max_batches=4) is None
    assert RV.split_batches(many, [], limit=200, max_batches=5) is not None


def test_split_batches_mixed_hunk_not_split_by_line():
    # Red when: an oversized mixed hunk (an old check removed and replaced with a new implementation) is split by line into
    # different batches; no batch sees both sides of the replacement, yet it counts as a full review and clears blockers
    hdr = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
    mixed = "@@ -1,20 +1,20 @@\n" + "".join(f"-check_{i}()\n" for i in range(20)) + "".join(f"+new_{i}()\n" for i in range(20))
    assert RV.split_batches(hdr + mixed, [], limit=260, max_batches=20) is None
    pure = "@@ -1,0 +1,40 @@\n" + "".join(f"+new_{i}()\n" for i in range(40))
    assert RV.split_batches(hdr + pure, [], limit=260, max_batches=20) is not None


def test_split_batches_extra_parts_get_heading():
    # Red when: batched old-blocker attachments lose their explanatory line (the model doesn't know these are deletions invisible in base..HEAD) / pieces dropped
    code = "diff --git a/src/a.py b/src/a.py\n@@ -1 +1 @@\n+" + "a" * 150 + "\n"
    extra = [f"--- src/a.py (relative to abcdef123)\n@@ -{i} +{i},0 @@\n-guard_{i}()" for i in range(6)]
    out = RV.split_batches(code, extra, limit=320, max_batches=9)
    assert out is not None and all(len(b) <= 320 for b in out)
    assert all(RV._EXTRA_HEAD in b for b in out if "guard_" in b)
    joined = "\n".join(out)
    assert all(f"-guard_{i}()" in joined for i in range(6))


def _two_big_files(repo, n=40):
    for name in ("a", "b"):
        (repo / "src" / f"{name}.py").write_text("".join(f"{name}{i} = {i}\n" for i in range(n)))


def test_run_over_limit_reviews_all_batches_and_counts_as_covered(repo, monkeypatch):
    # Red when: an over-cap diff is only reviewed once, truncated (the model never sees later files; no coverage, no round)
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    _two_big_files(repo)
    git(repo, "add", "-A")
    prompts = []

    def cap(task, chain=None):                    # batch 1 reports a high, batch 2 passes: verdicts merge into the whole run, not just the last batch
        prompts.append(task.prompt)
        f = [{"file": "src/a.py", "summary": "a has a problem", "severity": "high"}] if len(prompts) == 1 else []
        return fake_result(True, data={"verdict": "concerns" if f else "pass", "findings": f})
    v, p = RV.run(repo, run_agent_fn=cap)
    assert v.ok and "truncated" not in v.detail and "in 2 batches" in v.detail and v.detail.startswith("concerns")
    assert [b["summary"] for b in RV.list_blockers(repo)] == ["a has a problem"]
    assert len(prompts) == 2
    joined = "\n".join(prompts)
    assert "+a39 = 39" in joined and "+b39 = 39" in joined
    assert p is not None and json.loads(p.read_text())["truncated"] is False
    assert RV.staged_debt(repo) == []
    assert RV._rounds(RV._read_state(repo)) == 1


@pytest.mark.parametrize("bad", ["not_ok", "format"])
def test_run_any_batch_failure_voids_whole_review(repo, monkeypatch, bad):
    # Red when: batch 2 failing / malformed output still treats batch 1's verdict as the whole review (saved, coverage, round)
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda *a, **k: "")
    monkeypatch.setattr(RV, "record_debt", lambda *a, **k: "")
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    _two_big_files(repo)
    git(repo, "add", "-A")
    calls = []

    def flaky(task, chain=None):
        calls.append(1)
        if len(calls) == 1:
            return fake_result(True, data={"verdict": "pass", "findings": []})
        if bad == "not_ok":
            return fake_result(False, backend="", attempts=[Attempt("claude", "rate_limited", "x")])
        return fake_result(True, data={"verdict": "pass", "findings": "bad"})
    v, p = RV.run(repo, run_agent_fn=flaky)
    assert not v.ok and p is None and "batch 2/2" in v.detail
    assert RV.staged_debt(repo) == ["src/a.py", "src/b.py"]
    assert RV._rounds(RV._read_state(repo)) == 0


def _segment_start_blockers_over_limit(repo, monkeypatch):
    """Replays a real shape: the blocker's base is the segment start (branch point), and the base..HEAD code diff exceeds the cap;
    two blockers, one fixed (not reported again) and one not (reported again)."""
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    git(repo, "checkout", "-qb", "work")
    start = git(repo, "rev-parse", "HEAD").strip()
    _two_big_files(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big change")
    fixed = {"file": "src/a.py", "summary": "fixed problem", "severity": "high", "base": start}
    open_ = {"file": "src/b.py", "summary": "unfixed problem", "severity": "medium", "base": start}
    RV._write_state(repo, {"ts": 1, "rounds": 2, "blockers": [fixed, open_]})
    (repo / "src" / "a.py").write_text((repo / "src" / "a.py").read_text() + "fix = 1\n")
    git(repo, "commit", "-qam", "fix a")
    assert RV.segment_start(repo) == start and RV._code_diff_len(repo, start) > 600
    return start, open_


def test_batched_rereview_clears_fixed_and_counts_round_when_blocker_base_is_segment_start(repo, monkeypatch):
    # Red when: with blocker base = segment start and an over-cap diff every re-review is truncated —
    # fixed ones can't be cleared, no round counts, defer needs 3 rounds -> done can never pass
    start, open_ = _segment_start_blockers_over_limit(repo, monkeypatch)
    rereport = [{k: open_[k] for k in ("file", "summary", "severity")}]

    def review(task, chain=None):
        hit = "+b39 = 39" in task.prompt
        return fake_result(True, data={"verdict": "concerns" if hit else "pass", "findings": rereport if hit else []})
    v, _ = RV.run(repo, run_agent_fn=review)
    assert v.ok and "truncated" not in v.detail
    assert [b["summary"] for b in RV.list_blockers(repo)] == ["unfixed problem"]   # the fixed one cleared, the unfixed one re-reported and kept
    assert RV._rounds(RV._read_state(repo)) == 3                             # counts a round
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_to"] == fu.id
    assert RV.gate_problem(repo) == ""


def test_batched_rereview_cut_short_does_not_clear(repo, monkeypatch):
    # Red when: falling back to a truncated review beyond MAX_BATCHES still clears blockers / counts rounds
    _segment_start_blockers_over_limit(repo, monkeypatch)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)
    v, _ = RV.run(repo, run_agent_fn=_concerns([]))
    assert v.ok and "truncated" in v.detail
    assert len(RV.list_blockers(repo)) == 2 and RV._rounds(RV._read_state(repo)) == 2


def test_batch_prompts_list_every_batch_files(repo, monkeypatch):
    # Red when: with batching each batch only knows its own files; the model doesn't know which batch holds callers / callees
    # across batches and isn't asked to read the other end to check
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    _two_big_files(repo)
    git(repo, "add", "-A")
    prompts = []
    RV.run(repo, run_agent_fn=lambda t, chain=None: (prompts.append(t.prompt),
                                                       fake_result(True, data={"verdict": "pass", "findings": []}))[1])
    assert len(prompts) == 2
    for pr in prompts:
        assert "batch 1 src/a.py" in pr and "batch 2 src/b.py" in pr and "cross-batch" in pr


def test_whole_reviewable_counts_blocker_attachments(repo, monkeypatch):
    # Red when: only the code diff is measured, ignoring the old-blocker attachment that review must carry — the code diff fits
    # in batches but with the attachment exceeds the batch cap, yet it's judged "fully reviewable"; unreachable old blockers aren't exempted and rounds freeze
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 300)
    monkeypatch.setattr(RV, "MAX_BATCHES", 2)
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "g.py").write_text("".join(f"guard_{i}()\n" for i in range(30)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add check")
    xb = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "g.py").write_text("ok = 1\n")
    (repo / "src" / "x.py").write_text("x = 5\n")
    git(repo, "commit", "-qam", "remove check")
    RV._write_state(repo, {"ts": 1, "rounds": 0, "blockers": [
        {"file": "src/g.py", "summary": "old problem", "severity": "high", "base": xb}]})
    assert len(RV._code_diff(repo, base)) <= 300                     # the code diff alone fits in one batch
    assert RV._whole_reviewable(repo, base) is False                 # with the attachment (30 deleted lines) it doesn't fit in 2 batches


def test_unreviewable_not_excused_when_batches_can_cover(repo, monkeypatch):
    # Red when: old blockers fully reviewable in batches are still exempted for "over MAX_DIFF_CHARS", so small late-start reviews pad rounds
    _rebased_over_foreign(repo, monkeypatch)
    monkeypatch.setattr(RV, "MAX_BATCHES", 6)
    blk = RV._read_state(repo)["blockers"][0]
    foreign = git(repo, "rev-parse", "main").strip()
    assert RV._unreviewable(repo, foreign, blk, {}) is False


# ---------------------------------------------------------------- full re-review count: leftovers after round 3 may close out via follow-ups

def test_whole_segment_reviews_count_runs_and_release_defer_when_rounds_stuck(repo, monkeypatch):
    # Red when (seen for real: "only one of three reviews counted as a full re-review", "the machine counted two rounds; backlog defer refused"):
    # after a rebase the old blocker's base is unreachable but reviewable in full from it (no exemption); three whole-segment reviews from the segment start leave rounds at 2 -> defer / done always refused
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    for _ in range(3):
        v, _ = RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
        assert v.ok and "truncated" not in v.detail
    st = RV._read_state(repo)
    assert RV._rounds(st) == 2 and RV._runs(st) == 3 and st["run_note"] == ""   # strict rounds unchanged; full re-reviews counted separately
    fu = B.Backlog(repo).add("follow-up: old problem", kind="bug")
    assert RV.defer_blockers(repo, fu.id, "all")[0]["deferred_round"] == 3
    assert RV.gate_problem(repo) == ""
    assert RV._runs(RV._read_state(repo)) == 0                            # this segment closes: runs reset together with rounds


def test_review_later_than_segment_start_does_not_count_run_and_defer_says_why(repo, monkeypatch):
    # Red when: reviewing only the last small commit (start later than the segment start) counts as a full re-review; or the defer refusal doesn't say why the last run didn't count and what the right path is
    _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    for _ in range(3):
        v, _ = RV.run(repo, base="HEAD~1", run_agent_fn=_concerns([]))
        assert v.ok
    st = RV._read_state(repo)
    assert RV._runs(st) == 0 and "is later than this segment's start" in st["run_note"]
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="only 2 re-review rounds") as e:
        RV.defer_blockers(repo, fu.id, "all")
    assert "last run didn't count: " in str(e.value) and "without --base" in str(e.value) and "backlog add" in str(e.value)
    assert "only after 3 rounds can unfixable ones be registered as follow-up items and released" in RV.gate_problem(repo)   # the done refusal also says what's missing


def test_staged_truncated_or_moved_reviews_do_not_count_runs(repo, monkeypatch):
    # Red when: staged reviews / truncated diffs / HEAD moving during review count as full re-reviews (three incomplete reviews add up to release)
    _three_rounds_with_high(repo, monkeypatch, rounds=1)                  # staged review
    st = RV._read_state(repo)
    assert RV._runs(st) == 0 and st["run_note"].startswith("staged review doesn't count")
    git(repo, "commit", "-qm", "c")
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 10)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)
    v, _ = RV.run(repo, run_agent_fn=_concerns(_HIGH))
    assert v.ok and "truncated" in v.detail and RV._runs(RV._read_state(repo)) == 0
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 100000)

    def moving(t, chain=None):
        (repo / "src" / "x.py").write_text("x = 77\n")
        git(repo, "commit", "-qam", "commit during review")
        return fake_result(True, data={"verdict": "concerns", "findings": _HIGH})
    v, _ = RV.run(repo, run_agent_fn=moving)
    st = RV._read_state(repo)
    assert v.ok and RV._runs(st) == 0 and "HEAD changed" in st["run_note"]


def test_unreviewed_marking_keeps_run_count(repo, monkeypatch):
    # Red when: marking "unreviewed" after all three tiers fail rewrites state without runs, wiping accumulated full re-reviews
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda *a, **k: "")
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    RV.run(repo, base=foreign, run_agent_fn=_concerns([]))
    assert RV._runs(RV._read_state(repo)) == 1
    RV.run(repo, base=foreign, run_agent_fn=lambda t, chain=None: fake_result(
        False, backend="", attempts=[Attempt("claude", "rate_limited", "x")]))
    assert RV._runs(RV._read_state(repo)) == 1


def test_runs_reset_when_review_clears_all_blockers(repo, nodebt):
    # Red when: full re-reviews don't reset after a re-review clears all blockers (segment closed), so first-round blockers of the next segment can be handed off with the old count
    _staged_change(repo, "x = 81\n")
    git(repo, "commit", "-qm", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    v, _ = RV.run(repo, run_agent_fn=_concerns(_HIGH))
    assert v.ok and RV._runs(RV._read_state(repo)) == 1
    v, _ = RV.run(repo, run_agent_fn=_pass)
    st = RV._read_state(repo)
    assert v.ok and st["blockers"] == [] and RV._runs(st) == 0


def test_legacy_deferral_without_round_released_by_runs(repo):
    # Red when: release (_split) only accepts strict rounds — old links without deferred_round are still blocked with 3 full re-reviews and rounds at 2
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV._write_state(repo, {"ts": 1, "rounds": 2, "runs": 3, "blockers": [
        {"file": "src/x.py", "summary": "old problem", "severity": "high", "deferred_to": fu.id}]})
    assert RV.gate_problem(repo) == ""
    assert RV.released(repo)[1] == 3


def test_older_base_counts_run_only_when_upstream_and_segment_files_disjoint(repo, monkeypatch):
    # Red when: a start earlier than the segment start always counts as a full re-review — upstream changed x.py before the
    # segment start and this segment reverted it to an older base's form; `base..HEAD` can't show that revert, yet runs keep accumulating to the defer threshold
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "work")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert 1\n")
    git(repo, "commit", "-qam", "branch first version")
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "upstream changes x")
    seg = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "main")
    (repo / "src" / "x.py").write_text("x = 1\n")                         # this segment reverts that upstream change to the old form
    (repo / "src" / "y.py").write_text("y = 1\n")                         # another change in this segment: init..HEAD only shows this one
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "this segment reverts x, adds y")
    assert git(repo, "diff", "--name-only", init, "HEAD", "--", "src").split() == ["src/y.py"]
    assert RV.segment_base(repo) == seg
    note = RV.whole_segment_problem(repo, init)
    assert "src/x.py" in note and f"--base {seg[:12]}" in note
    v, _ = RV.run(repo, base=init, run_agent_fn=_concerns([]))
    st = RV._read_state(repo)
    assert v.ok and RV._runs(st) == 0 and f"--base {seg[:12]}" in st["run_note"]
    assert RV.whole_segment_problem(repo, seg) == ""


def test_older_base_without_overlap_still_counts_run(repo, monkeypatch):
    # Red when: to avoid missing reverts, "start earlier than the segment start" never counts — after a rebase old blockers pull the default start earlier and it never adds up
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    init = git(repo, "rev-parse", f"{foreign}~1").strip()
    assert RV.segment_base(repo) == foreign and RV.whole_segment_problem(repo, init) == ""
    v, _ = RV.run(repo, base=init, run_agent_fn=_concerns(_HIGH))             # one left unfixed: the segment isn't closed, runs don't reset
    assert v.ok and "truncated" not in v.detail and RV._runs(RV._read_state(repo)) == 1


def test_defer_refusal_names_segment_base_even_when_last_run_counted(repo, monkeypatch):
    # Red when: with too few rounds and the last run counted (no "didn't count" reason), the defer refusal only says "without --base"
    # and gives no segment start — with the default start pulled earlier by old blockers and repeatedly truncated, the session has no way forward
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    RV._write_state(repo, {"ts": 1, "rounds": 1, "runs": 1, "run_note": "", "blockers": [
        {"file": "src/x.py", "summary": "old problem", "severity": "high", "base": foreign}]})
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="only 1 re-review rounds") as e:
        RV.defer_blockers(repo, fu.id, "all")
    assert "last run didn't count" not in str(e.value) and f"--base {foreign[:12]}" in str(e.value)


def test_truncated_note_points_at_segment_base(repo, monkeypatch):
    # Red when: with the default start pulled earlier and the diff truncated, it only says "doesn't count" without the `--base <this segment start>` path
    foreign = _rebased_over_foreign(repo, monkeypatch)
    v, _ = RV.run(repo, run_agent_fn=_concerns([]))
    st = RV._read_state(repo)
    assert "truncated" in v.detail and f"--base {foreign[:12]}" in st["run_note"]
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="last run didn't count: diff over the cap, truncated") as e:
        RV.defer_blockers(repo, fu.id, "all")
    assert f"--base {foreign[:12]}" in str(e.value)


def test_legacy_deferral_stamped_with_runs_when_defer_closes_segment(repo):
    # Red when: with strict rounds 2 and full re-reviews 3, handing off the last one back-records old links without deferred_round
    # with the strict 2, and runs reset -> previously released old links block done again
    old = B.Backlog(repo).add("old follow-up", kind="bug")
    fu = B.Backlog(repo).add("new follow-up", kind="bug")
    RV._write_state(repo, {"ts": 1, "rounds": 2, "runs": 3, "blockers": [
        {"file": "src/x.py", "summary": "old problem", "severity": "high", "deferred_to": old.id},
        {"file": "src/x.py", "summary": "new problem", "severity": "high"}]})
    RV.defer_blockers(repo, fu.id, "2")                                   # numbers include handed-off ones: number 2 is the new problem
    st = RV._read_state(repo)
    assert [b["deferred_round"] for b in st["blockers"]] == [3, 3] and RV._runs(st) == 0
    assert RV.gate_problem(repo) == ""


def test_legacy_deferral_stamped_with_runs_when_review_closes_segment(repo, nodebt):
    # Red when: same as above, entered via a re-review clearing the last un-handed-off blocker (update_state's _settle)
    _staged_change(repo, "x = 81\n")
    git(repo, "commit", "-qm", "c")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    start = git(repo, "rev-parse", "HEAD~1").strip()
    old = B.Backlog(repo).add("old follow-up", kind="bug")
    RV._write_state(repo, {"ts": 1, "rounds": 1, "runs": 2, "blockers": [
        {"file": "src/x.py", "summary": "old problem", "severity": "high", "deferred_to": old.id},
        {"file": "src/x.py", "summary": "new problem", "severity": "high", "base": start}]})
    v, _ = RV.run(repo, run_agent_fn=_pass)
    st = RV._read_state(repo)
    assert v.ok and [b.get("summary") for b in st["blockers"]] == ["old problem"]
    assert st["blockers"][0]["deferred_round"] == 3 and RV._rounds(st) == 0 and RV._runs(st) == 0
    assert RV.gate_problem(repo) == ""


def test_non_ascii_code_path_is_reviewed(repo, nodebt):
    # Red when: git quotes / escapes non-ASCII paths by default (`"src/\346\265\213.py"`), `_is_code_path` doesn't recognize them,
    # the whole file skips review — and that run (which also changed ordinary files) still counts rounds / runs, so unreviewed files reach the defer threshold (the non-ASCII file name below is deliberate test data)
    init = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "测试.py").write_text("guard = 0\n")
    (repo / "src" / "x.py").write_text("x = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change a non-ASCII file")
    seen: list[str] = []

    def capture(t, chain=None):
        seen.append(t.prompt)
        return fake_result(True, data={"verdict": "concerns", "findings": _HIGH})
    v, _ = RV.run(repo, base=init, run_agent_fn=capture)
    assert v.ok and seen and "src/测试.py" in seen[0]
    assert "src/测试.py" in RV.code_blobs(RV._blob_map(RV._run_git(repo, "diff", f"{init}..HEAD", "--raw", "-M", "--no-abbrev")))


def test_base_ref_moving_during_review_does_not_count_run(repo, monkeypatch):
    # Red when: --base is resolved only after the review, and when that ref moves from inside the segment to the segment start during the review, a run that only saw the tail counts as a full re-review
    foreign = _rebased_over_foreign(repo, monkeypatch, foreign_chars=40)
    git(repo, "branch", "tmpbase", "HEAD~1")

    def moving_ref(t, chain=None):
        git(repo, "update-ref", "refs/heads/tmpbase", foreign)
        return fake_result(True, data={"verdict": "concerns", "findings": _HIGH})
    v, _ = RV.run(repo, base="tmpbase", run_agent_fn=moving_ref)
    st = RV._read_state(repo)
    assert v.ok and RV._runs(st) == 0 and "is later than this segment's start" in st["run_note"]


def test_overlap_check_ignores_non_code_files(repo, monkeypatch):
    # Red when: upstream and this segment both changing progress.md (almost every item does) counts as "intersecting" — never adding up even with all code reviewed
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    (repo / "progress.md").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "progress")
    init = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "work")
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert 1\n")
    git(repo, "commit", "-qam", "branch first version")
    git(repo, "checkout", "-q", "main")
    (repo / "progress.md").write_text("upstream\na\n")
    git(repo, "commit", "-qam", "upstream progress")
    seg = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "main")
    (repo / "progress.md").write_text("upstream\na\nmine\n")
    (repo / "src" / "x.py").write_text("x = 9\n")
    git(repo, "commit", "-qam", "this segment changes code + progress")
    assert RV.segment_base(repo) == seg and RV.whole_segment_problem(repo, init) == ""


# ---------------------------------------------------------------- large items over the batch cap: --all-batches (bl-831a95ca)

def _over_batch_cap(repo, monkeypatch):
    """Replays a real shape: the whole segment's code diff exceeds MAX_DIFF_CHARS × MAX_BATCHES, blocker base = segment start, 2 rounds so far."""
    _, open_ = _segment_start_blockers_over_limit(repo, monkeypatch)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)
    return {k: open_[k] for k in ("file", "summary", "severity")}


def test_over_batch_cap_default_review_points_to_all_batches(repo, monkeypatch):
    # Red if: over the batch cap it only says "truncated, no round", done / defer refusals give no way forward and the item is stuck
    _over_batch_cap(repo, monkeypatch)
    v, _ = RV.run(repo, run_agent_fn=_concerns([]))
    assert v.ok and "truncated" in v.detail and "--all-batches" in v.detail and "all 2 batches" in v.detail
    assert RV._rounds(RV._read_state(repo)) == 2 and len(RV.list_blockers(repo)) == 2
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    with pytest.raises(ValueError, match="--all-batches"):
        RV.defer_blockers(repo, fu.id, "all")
    assert "--all-batches" in RV.gate_problem(repo)


def test_all_batches_reviews_whole_over_cap_segment_and_releases_defer(repo, monkeypatch):
    # Red if: --all-batches is still limited by MAX_BATCHES (truncated, no round), or later batches aren't given to the model
    rereport = _over_batch_cap(repo, monkeypatch)
    prompts = []

    def review(task, chain=None):
        prompts.append(task.prompt)
        hit = "+b39 = 39" in task.prompt
        return fake_result(True, data={"verdict": "concerns" if hit else "pass", "findings": [rereport] if hit else []})
    v, p = RV.run(repo, run_agent_fn=review, all_batches=True)
    assert v.ok and "truncated" not in v.detail and len(prompts) == 2
    assert "+a39 = 39" in "\n".join(prompts) and json.loads(p.read_text())["truncated"] is False
    assert [b["summary"] for b in RV.list_blockers(repo)] == ["unfixed problem"]
    assert RV._rounds(RV._read_state(repo)) == 3
    fu = B.Backlog(repo).add("follow-up", kind="bug")
    RV.defer_blockers(repo, fu.id, "all")
    assert RV.gate_problem(repo) == ""


def test_all_batches_one_failed_batch_still_voids_review(repo, monkeypatch):
    # Red if: with --all-batches a failed batch still counts a round / clears blockers (criteria loosened)
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda *a, **k: "")
    _over_batch_cap(repo, monkeypatch)
    calls = []

    def review(task, chain=None):
        calls.append(1)
        if len(calls) == 2:
            return fake_result(False, backend="", attempts=[Attempt("claude", "rate_limited", "x")])
        return fake_result(True, data={"verdict": "pass", "findings": []})
    v, p = RV.run(repo, run_agent_fn=review, all_batches=True)
    assert not v.ok and p is None and len(calls) == 2
    assert RV._rounds(RV._read_state(repo)) == 2 and len(RV.list_blockers(repo)) == 2


def _rewrite_one_hunk(repo, lines):
    """Replacing the whole of x.py = one mixed add / delete hunk."""
    (repo / "src" / "x.py").write_text("".join(f"old{i} = {i}\n" for i in range(lines)))
    git(repo, "commit", "-qam", "old content")
    (repo / "src" / "x.py").write_text("".join(f"new{i} = {i}\n" for i in range(lines)))
    git(repo, "add", "-A")


def test_all_batches_keeps_unsplittable_hunk_whole(repo, monkeypatch):
    # Red if: a large rewrite (one mixed hunk over the cap) can't be split → truncated and no round even with --all-batches;
    # or the hunk is split across two batches (none sees both before and after)
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    _rewrite_one_hunk(repo, 50)                                  # hunk ≈ 1100 bytes: over 600, within the whole-hunk cap
    prompts = []

    def review(task, chain=None):
        prompts.append(task.prompt)
        return fake_result(True, data={"verdict": "pass", "findings": []})
    v, _ = RV.run(repo, run_agent_fn=review)
    assert "truncated" in v.detail and "--all-batches" in v.detail       # default criteria unchanged
    prompts.clear()
    v, _ = RV.run(repo, run_agent_fn=review, all_batches=True)
    assert v.ok and "truncated" not in v.detail and len(prompts) == 1
    assert "-old0 = 0" in prompts[0] and "+new49 = 49" in prompts[0]


def test_all_batches_hunk_beyond_oversize_still_truncates(repo, monkeypatch):
    # Red if: a whole-hunk batch has no cap (a huge hunk goes to the model as is); or the hint still says to add --all-batches
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 100)
    monkeypatch.setattr(RV, "OVERSIZE_BYTES", 400)
    _rewrite_one_hunk(repo, 50)
    for all_batches in (False, True):
        v, _ = RV.run(repo, run_agent_fn=_concerns([]), all_batches=all_batches)
        assert "truncated" in v.detail and "cannot review everything" in v.detail and "do this" not in v.detail
    assert RV._rounds(RV._read_state(repo)) == 0


def test_cli_review_passes_all_batches(monkeypatch, capsys):
    # Red if: the CLI lacks --all-batches / doesn't pass it to run
    from gideon.dev import cli as CLI
    seen = []
    monkeypatch.setattr(RV, "run", lambda root, base="", all_batches=False: (
        seen.append((base, all_batches)), (RV.Verdict(True, detail="no code changes to review"), None))[1])
    assert CLI.main(["review"]) == 0 and CLI.main(["review", "--base", "abc", "--all-batches"]) == 0
    assert seen == [("", False), ("abc", True)]


def test_whole_hunk_prompt_fits_command_line_backends(repo, monkeypatch):
    # Red if: the whole-hunk cap counted in characters lets through more than the claude single argument / agy 110k bytes can start when Codex is absent,
    # so a batch the code judged reviewable fails the whole run; a Chinese character is three bytes, the cap must be in bytes
    from gideon.agents import agy
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    (repo / "src" / "x.py").write_text("".join(f"a = '旧内容旧内容旧内容旧内容'  # {i}\n" for i in range(700)))
    git(repo, "commit", "-qam", "old content")
    (repo / "src" / "x.py").write_text("".join(f"a = '新内容新内容新内容新内容'  # {i}\n" for i in range(700)))
    git(repo, "add", "-A")
    prompts = []

    def review(task, chain=None):
        prompts.append(task.prompt + agy.NO_SEARCH_HINT)
        return fake_result(True, data={"verdict": "pass", "findings": []})
    v, _ = RV.run(repo, run_agent_fn=review, all_batches=True)
    size = len(RV._run_git(repo, "diff", "--cached").encode())
    assert 60_000 < size < RV.OVERSIZE_BYTES and "truncated" not in v.detail
    assert len(prompts[0].encode()) <= agy.PROMPT_MAX_BYTES
    assert RV.OVERSIZE_BYTES + len(RV.PROMPT.encode()) + RV.MANIFEST_MAX + 1500 <= agy.PROMPT_MAX_BYTES


def test_whole_hunk_limit_is_exact(monkeypatch):
    # Red if: the cap check counts the continuation marker the first chunk doesn't print, so a hunk exactly at the limit is judged over
    head = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py"
    text = head + "\n@@ -1,3 +1,3 @@\n" + "\n".join(["-旧" * 20, "+新" * 20] * 3)
    n = len(text.encode())
    assert RV._split_unit(text, 100, n) == [text]
    assert RV._split_unit(text, 100, n - 1) is None


def test_batch_manifest_is_capped():
    # Red if: with unlimited batches the file list grows with the file count and every batch prompt carries it
    # capped in bytes: a Chinese path character is three bytes, a character cap would exceed the room left for a whole hunk
    batches = [f"diff --git a/src/模块/很长的中文文件名{i}.py b/src/模块/很长的中文文件名{i}.py" for i in range(500)]
    out = RV.batch_manifest(batches)
    assert len(out.encode()) < RV.MANIFEST_MAX + 150 and "list too long" in out


def test_truncated_rerun_keeps_complete_record(repo, monkeypatch):
    # Red if: after a full --all-batches review, a default run on the same change writes a truncated record over the full one, marking it unreviewed again
    monkeypatch.setattr(RV, "_record_low_debt", lambda root, low: None)
    monkeypatch.setattr(RV, "MAX_DIFF_CHARS", 600)
    monkeypatch.setattr(RV, "MAX_BATCHES", 1)
    _two_big_files(repo)
    git(repo, "add", "-A")
    ok = lambda t, chain=None: fake_result(True, data={"verdict": "pass", "findings": []})
    _, p = RV.run(repo, run_agent_fn=ok, all_batches=True)
    assert RV.staged_debt(repo) == []
    v, p2 = RV.run(repo, run_agent_fn=_concerns([]))
    assert "truncated" in v.detail and p2 != p and json.loads(p.read_text())["truncated"] is False
    assert json.loads(p2.read_text())["verdict"].startswith("concerns")     # the printed path points at this run's verdict
    assert RV.staged_debt(repo) == []
