# -*- coding: utf-8 -*-
"""backlog done checks commits are on origin/main: unpushed / pushed / rebased / undecidable / no code + CLI wiring.
Real git in temp repos (origin is a local bare repo), no network."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import backlog as B
from gideon.dev import cli
from gideon.dev import donelanded as DL


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """origin (bare) + main (shared main checkout) + work (linked worktree dispatch made on main, this session) + other (another session)."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    origin, main, work, other = (tmp_path / n for n in ("origin.git", "main", "work", "other"))
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(main), cwd=tmp_path)
    commit(main, "a.txt", "1\n", "init")
    sh("push", "-q", "origin", "HEAD:main", cwd=main)
    sh("worktree", "add", "-q", "-b", "dispatch/bl-x", str(work), "origin/main", cwd=main)
    sh("clone", "-q", str(origin), str(other), cwd=tmp_path)
    return origin, work, other


def sh(*a, cwd) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(where: Path, name: str, text: str, msg: str) -> str:
    (where / name).write_text(text)
    sh("add", name, cwd=where)
    sh("commit", "-q", "-m", msg, cwd=where)
    return sh("rev-parse", "HEAD", cwd=where)


def ev(*shas: str) -> str:
    return "tests/test_x.py green;commit " + " ".join(s[:8] for s in shas) + ";实测:ran for real on server"


def rebase_onto_other(work: Path, other: Path, c: str) -> str:
    """Another session pushed first → this session pull --rebase (ids change) → the new id after rebase."""
    commit(other, "o.txt", "o\n", "another session pushes first")
    sh("push", "-q", "origin", "HEAD:main", cwd=other)
    sh("branch", "old", c, cwd=work)                       # the pre-rebase commit is still local (reflog / other branches)
    sh("pull", "-q", "--rebase", "origin", "main", cwd=work)
    return sh("rev-parse", "HEAD", cwd=work)


# ---------------------------------------------------------------- five cases

def test_not_pushed_commit_is_refused_and_named(repo):
    # Red if: done doesn't check commit ids (done although never pushed) / the rejection doesn't name which
    _, work, _ = repo
    c = commit(work, "b.txt", "x\n", "feat: unpushed")
    r = DL.check(work, ev(c))
    assert r.problem and c[:8] in r.problem and "is not on origin/main" in r.problem
    assert "HEAD has 1 commits not pushed" in r.problem


def test_pushed_commit_passes_evidence_unchanged(repo):
    # Red if: a pushed commit is rejected too / evidence is rewritten on pass
    _, work, _ = repo
    c = commit(work, "b.txt", "x\n", "feat: pushed")
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    e = ev(c)
    r = DL.check(work, e)
    assert r.problem == "" and r.evidence == e and r.checked == [c] and r.remapped == {}


def test_unpushed_head_refused_even_if_evidence_commits_landed(repo):
    # Red if: only the id in evidence is checked, not the current worktree HEAD (cite an old pushed id, new commit unpushed, done)
    _, work, _ = repo
    c = commit(work, "b.txt", "x\n", "feat: pushed")
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    commit(work, "c.txt", "y\n", "progress: unpushed")
    r = DL.check(work, ev(c))
    assert "HEAD has 1 commits not pushed" in r.problem


@pytest.mark.parametrize("retitle", [False, True])
def test_rebased_commit_matched_and_evidence_remapped(repo, retitle):
    # Red if: a changed id after rebase is rejected (not recognised by subject+author time / patch-id) / evidence isn't switched to the id on main
    _, work, other = repo
    c = commit(work, "b.txt", "x\n", "feat: before rebase")
    rebase_onto_other(work, other, c)
    if retitle:                                            # subject was edited → only patch-id can match
        sh("commit", "-q", "--amend", "-m", "feat: subject changed", cwd=work)
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    new = sh("rev-parse", "HEAD", cwd=work)
    assert new != c
    r = DL.check(work, ev(c))
    assert r.problem == "" and r.remapped == {c[:8]: new}
    body = r.evidence.split(DL.REMAP_NOTE)[0]
    assert c[:8] not in body and new[:8] in body
    assert f"{c[:8]}→{new[:8]}" in r.evidence and "实测:ran" in r.evidence


@pytest.mark.parametrize("same_date,other_file", [(False, "b.txt"), (True, "z.txt")])
def test_rebase_match_does_not_accept_a_different_change(repo, monkeypatch, same_date, other_file):
    # Red if: rebase matching is too loose (subject only / same-second subject+author time / any commit in range), an unpushed change claimed by another's same-titled commit
    _, work, other = repo
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-12-15T19:54:00")
    c = commit(work, "b.txt", "mine\n", "progress: same subject")
    if not same_date:
        monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-12-15T19:55:00")
    commit(other, other_file, "theirs\n", "progress: same subject")
    sh("push", "-q", "origin", "HEAD:main", cwd=other)
    r = DL.check(work, ev(c))
    assert c[:8] in r.problem and "no subject / patch-id match after rebase either" in r.problem


def test_undecidable_is_refused_not_passed(repo):
    # Red if: undecidable (fetch fails / id unknown locally / not a git repo) counts as a pass
    origin, work, _ = repo
    head = sh("rev-parse", "HEAD", cwd=work)
    r = DL.check(work, "commit deadbee1;实测:ran for real on server")
    assert "deadbee1 is unknown locally" in r.problem and "@deadbee1" in r.problem
    sh("remote", "set-url", "origin", str(origin) + "-gone", cwd=work)
    r = DL.check(work, ev(head))
    assert "can't tell" in r.problem and "⛔ can't tell is not a pass" in r.problem
    nowhere = work.parent / "not-a-repo"
    nowhere.mkdir()
    assert DL.check(nowhere, "no code commit;实测:ran for real on server").problem


def test_no_commit_needs_explicit_no_code_marker(repo):
    # Red if: evidence with no commit id passes (without "no code commit") / "no code commit" skips the HEAD check
    _, work, _ = repo
    r = DL.check(work, "tests/test_x.py green;实测:ran for real on server")
    assert "no code commit" in r.problem and "no commit id" in r.problem
    assert DL.check(work, "no code commit;checked HA logs;实测:ran for real on server").problem == ""
    commit(work, "b.txt", "x\n", "quietly changed, unpushed")
    assert "HEAD has 1 commits not pushed" in DL.check(work, "no code commit;实测:ran for real on server").problem


# ---------------------------------------------------------------- recognising ids

def test_candidates_skip_ids_paths_words_and_foreign_repo_refs():
    # Red if: item ids / uuid / paths / English words / another repo's `<repo>@<sha>` are taken as this repo's commits and block done; real ids missed
    e = ("bl-1d356645 gf-0a1b2c3d 00000000-0000-4000-8000-0000000000aa knowledge/gideon-dev/ab12cd3.md "
         "defaced facade dev-harness@abc1234f 10745 passed;commit 4f67a00a、17739f58 ,7e1c2d3.;20261215")
    assert DL.candidates(e) == [("4f67a00a", True), ("17739f58", True), ("7e1c2d3", True), ("20261215", False)]
    # strings outside a "提交 / commit" clause (file hash, another repo's origin/main id, dev-review run id) don't block when unknown locally; known ones are checked
    e2 = "hash 3a081117 unchanged;dev_harness(= origin/main 172bf754);dev-review 3 rounds(4a05ac7d015763c6);commit abc1234"
    assert DL.candidates(e2) == [("3a081117", False), ("172bf754", False), ("4a05ac7d015763c6", False), ("abc1234", True)]


def test_unknown_hash_outside_commit_clause_not_blocking_but_local_commit_checked_anywhere(repo):
    # Red if: a file hash / another repo's id (outside a commit clause) blocks done too; or a real local commit outside a commit clause is missed
    _, work, _ = repo
    assert DL.check(work, "no code commit;hash 3a081117 unchanged;实测:ran for real on server").problem == ""
    c = commit(work, "b.txt", "x\n", "unpushed")
    sh("reset", "-q", "--hard", "HEAD~1", cwd=work)      # HEAD back at the pushed position, only the one in evidence is unpushed
    r = DL.check(work, f"no code commit;changes in {c[:8]};实测:ran for real on server")
    assert c[:8] in r.problem and "is not on origin/main" in r.problem


def test_uncommitted_tracked_change_refused(repo):
    # Red if: only HEAD-is-ancestor-of-origin/main is checked, so uncommitted changes (new worktree HEAD = origin/main) still pass done
    _, work, _ = repo
    (work / "a.txt").write_text("changed, not committed\n")
    r = DL.check(work, "no code commit;实测:ran for real on server")
    assert "uncommitted changes" in r.problem and "a.txt" in r.problem
    (work / "new.txt").write_text("untracked files don't count\n")
    sh("checkout", "-q", "--", "a.txt", cwd=work)
    assert DL.check(work, "no code commit;实测:ran for real on server").problem == ""


def test_ops_skips_worktree_checks_but_not_evidence_commits(repo):
    # Red if: an ops item (in the main checkout) is blocked by others' unpushed commits / uncommitted changes there; or ops doesn't check cited commits
    _, work, _ = repo
    c = commit(work, "b.txt", "x\n", "someone else's unpushed")
    (work / "a.txt").write_text("someone else's WIP\n")
    assert DL.check(work, "no code commit;checked logs;实测:ran for real on server", ops=True).problem == ""
    assert "no code commit" in DL.check(work, "checked logs;实测:ran for real on server", ops=True).problem
    assert c[:8] in DL.check(work, f"commit {c[:8]};实测:ran for real on server", ops=True).problem


def test_no_code_marker_is_not_commit_context_and_remap_note_reusable():
    # Red if: a hash in the "no code commit" clause must be a commit; old ids in the remap note must be known commits on reopen + resubmit
    assert DL.candidates("no code commit — checked the abc1234f log") == [("abc1234f", False)]
    again = DL._rewrite("commit abc1234f;实测:ran for real on server", {"abc1234f": "1" * 40})
    assert ("abc1234f", False) in DL.candidates(again)


def test_main_checkout_skips_tree_checks_but_checks_cited_commits(repo):
    # Red if: others' unpushed commits / WIP in the shared main checkout block closing; or an unpushed commit cited there passes
    _, work, _ = repo
    main = work.parent / "main"
    assert DL.own_worktree(work) is True and DL.own_worktree(main) is False
    c = commit(main, "b.txt", "x\n", "someone else's unpushed")
    (main / "a.txt").write_text("someone else's WIP\n")
    assert DL.check(main, "no code commit;checked once;实测:ran for real on server").problem == ""
    assert c[:8] in DL.check(main, f"commit {c[:8]};实测:ran for real on server").problem


def test_nothing_to_check_skips_fetch(repo):
    # Red if: it fetches with no commit id and no tree check (ops / main checkout + "no code commit"), so ops items can't close offline
    origin, work, _ = repo
    sh("remote", "set-url", "origin", str(origin) + "-gone", cwd=work)
    boom = lambda r, rem: pytest.fail("should not fetch")
    assert DL.check(work, "no code commit;checked the outage;实测:ran for real on server", ops=True, fetch=boom).problem == ""
    assert "can't tell" in DL.check(work, "no code commit;实测:ran for real on server").problem       # own worktree: HEAD must be checked


def test_default_fetch_has_timeout_and_no_prompt(monkeypatch, tmp_path):
    # Red if: fetch has no timeout / interaction not disabled, a credential prompt or network stall hangs backlog done
    import subprocess as SP
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        raise SP.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(DL.subprocess, "run", fake)
    rc, out = DL.default_fetch(tmp_path, "origin")
    assert rc != 0 and "did not return" in out
    assert seen["timeout"] == DL.FETCH_TIMEOUT_S and seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_amended_unpushed_commit_not_mapped_to_pushed_original(repo):
    # Red if: amend keeps author time, same subject+time+email+files counts as "same commit after rebase", so extra changes not on main pass
    _, work, _ = repo
    main = work.parent / "main"
    sh("pull", "-q", "origin", "main", cwd=main)
    c = commit(main, "b.txt", "x\n", "feat: push a first version")
    sh("push", "-q", "origin", "HEAD:main", cwd=main)
    (main / "b.txt").write_text("x\none more line\n")
    sh("commit", "-q", "-a", "--amend", "--no-edit", cwd=main)
    c2 = sh("rev-parse", "HEAD", cwd=main)
    assert c2 != c
    r = DL.check(main, f"commit {c2[:8]};实测:ran for real on server")
    assert c2[:8] in r.problem and r.remapped == {}


def test_ambiguous_short_id_named_and_ascii_period_before_chinese(repo):
    # Red if: an ambiguous short id is reported as "unknown locally"; `abc1234.已推` (CJK after the period) isn't recognised as an id
    from gideon.dev import pushgate as P
    _, work, _ = repo

    def amb(root, *a, **kw):
        if a[:2] == ("cat-file", "-t") and a[2] == "abc1234":
            return 128, "error: short object ID abc1234 is ambiguous"
        return P.default_git(root, *a, **kw)
    assert "too short" in DL.check(work, "commit abc1234;实测:ran for real on server", git=amb).problem
    assert DL.candidates("提交 abc1234.已推") == [("abc1234", True)]      # Chinese by design: CJK right after the id


def test_all_digit_token_only_checked_if_it_is_a_commit(repo):
    # Red if: an all-digit string (date, count) unknown locally is rejected as a commit id
    _, work, _ = repo
    assert DL.check(work, "no code commit;10745123 passed;实测:ran for real on server").problem == ""


# ---------------------------------------------------------------- CLI wiring

@pytest.fixture
def cli_env(repo, monkeypatch):
    _, work, _ = repo
    C.registry()                                   # warm the cache from the real repo's registry first (item validate checks experts), then point the root at the temp repo
    monkeypatch.setattr(C, "REPO_ROOT", work)
    monkeypatch.setattr(B, "Backlog", lambda root=None, _B=B.Backlog: _B(work))
    monkeypatch.setattr("gideon.dev.findings.receipt_problem", lambda ev, kind, **kw: "")
    return work


def test_cli_done_refuses_unlanded_and_keeps_status(cli_env, capsys):
    # Red if: CLI backlog done doesn't call donelanded.check (rejected yet status becomes done)
    work = cli_env
    it = B.Backlog().add("x")
    c = commit(work, "b.txt", "x\n", "feat: unpushed")
    assert cli.main(["backlog", "done", it.id, "--evidence", ev(c)]) == 2
    assert "done rejected" in capsys.readouterr().err and B.Backlog().get(it.id).status == "open"
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    assert cli.main(["backlog", "done", it.id, "--evidence", ev(c)]) == 0
    assert B.Backlog().get(it.id).status == "done"


def test_cli_done_writes_remapped_evidence(cli_env, repo, capsys):
    # Red if: the remap after rebase is only computed in memory and the pre-rebase id is written to the item
    _, work, other = repo
    it = B.Backlog().add("x")
    c = commit(work, "b.txt", "x\n", "feat: before rebase")
    new = rebase_onto_other(work, other, c)
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    assert cli.main(["backlog", "done", it.id, "--evidence", ev(c)]) == 0
    got = B.Backlog().get(it.id).evidence
    assert new[:8] in got and f"{c[:8]}→{new[:8]}" in got
    assert "is from before the rebase" in capsys.readouterr().err


def test_cli_done_ops_item_not_blocked_by_main_checkout_state(cli_env, capsys):
    # Red if: the CLI doesn't pass kind=ops as ops=True, so ops items are blocked by others' unpushed commits / WIP in the main checkout
    work = cli_env
    it = B.Backlog().add("check something", kind="ops", expert="gideon-ha")
    commit(work, "b.txt", "x\n", "someone else's unpushed")
    (work / "a.txt").write_text("someone else's WIP\n")
    assert cli.main(["backlog", "done", it.id, "--evidence", "no code commit;checked logs;实测:ran for real on server"]) == 0, \
        capsys.readouterr().err
    assert B.Backlog().get(it.id).status == "done"
