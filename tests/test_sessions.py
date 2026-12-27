# -*- coding: utf-8 -*-
"""Personal session archive: classification, personal-only shipping, archived only after SHA256 verification,
incremental, never deletes sources; files the NAS already has are not re-shipped, bigger ones not overwritten.

The "NAS" is simulated with a local temp dir + bash: tar extraction and sha256 really run, just without ssh.
Session texts are Chinese user input by design.
"""
from __future__ import annotations

import fcntl
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon.sessions import archive as A
from gideon.sessions import scope as SC

ROOT = Path(__file__).resolve().parents[1]


def local_runner(nas: Path, tamper: bool = False):
    calls = []

    def run(cmd: str, data: bytes):
        calls.append(cmd)
        p = subprocess.run(["bash", "-c", cmd], input=data, capture_output=True, cwd=nas, timeout=60)
        out = p.stdout.decode()
        if tamper:
            out = out.replace(out[:4], "0000", 1) if out else out
        return p.returncode, out, p.stderr.decode()
    run.calls = calls
    run.uploads = lambda: [c for c in calls if "tar -xf" in c]
    return run


def claude_session(home: Path, profile: str, cwd: str, sid: str, text: str = "你好", sidecar: bool = False) -> Path:
    enc = A.encode(cwd)                       # Claude's real encoding: every non-alphanumeric becomes `-` (`model_accounts` → `model-accounts`)
    d = home / profile / "projects" / enc
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text(json.dumps({"type": "user", "cwd": cwd, "message": {"role": "user", "content": text}}) + "\n")
    if sidecar:
        (d / sid / "subagents").mkdir(parents=True)
        (d / sid / "subagents" / "agent-1.jsonl").write_text('{"x":1}\n')
    return f


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    nas = tmp_path / "nas"
    home.mkdir()
    nas.mkdir()
    return home, nas


def test_classify(env):
    home, _ = env
    assert A.classify(f"{home}/Personal/Gideon", home) == A.PERSONAL
    assert A.classify("/Users/rusty/Personal/x", home) == A.PERSONAL
    assert A.classify(f"{home}/Work/acme", home) == A.WORK
    assert A.classify(f"{home}/code/pods/p1", home) == A.WORK
    assert A.classify(str(home), home) == A.UNKNOWN
    assert A.classify("/private/tmp/x/Personal", home) == A.UNKNOWN          # a nested Personal does not count
    assert A.classify(f"{home}/Work/acme", home, {"s1": A.PERSONAL}, "s1") == A.PERSONAL  # explicit override


def test_only_personal_sessions_are_archived_and_verified(env):
    # Red if: work / unknown sessions are shipped to personal, or recorded as archived without sha256 verification
    home, nas = env
    p = claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1", "Gideon 计划", sidecar=True)
    claude_session(home, ".claude_all", f"{home}/Work/acme", "w1")
    claude_session(home, ".claude", str(home), "u1")
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, local_runner(nas), host="mac", nas_root="t/personal")
    assert len(rep.archived) == 1 and rep.work == 1 and len(rep.unknown) == 1 and not rep.failed
    dest = nas / "t/personal/claude/mac/.claude_all/projects" / p.parent.name
    assert (dest / "p1.jsonl").read_bytes() == p.read_bytes()
    assert (dest / "p1/subagents/agent-1.jsonl").exists()                    # companion dir shipped too
    assert not list(nas.rglob("w1.jsonl")) and not list(nas.rglob("u1.jsonl"))
    assert p.exists()                                                       # source not deleted
    assert json.loads((home / "idx.json").read_text())[str(p)]["sha256"] == A.sha256(p)


def test_incremental_only_resends_changed_files(env):
    home, nas = env
    p = claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1")
    idx = A.Index(home / "idx.json")
    run = local_runner(nas)
    A.sync(home, idx, run, host="mac")
    rep = A.sync(home, A.Index(home / "idx.json"), run, host="mac")
    assert rep.skipped == 1 and not rep.archived and len(run.calls) == 2   # unchanged -> the NAS isn't contacted (previous round = compare + upload)
    with p.open("a") as fh:
        fh.write('{"type":"assistant"}\n')
    rep = A.sync(home, A.Index(home / "idx.json"), run, host="mac")
    assert len(rep.archived) == 1 and len(run.uploads()) == 2


def test_checksum_mismatch_is_not_archived(env):
    # Red if: a mismatching remote sha256 is still recorded as archived
    home, nas = env
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1")
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, local_runner(nas, tamper=True), host="mac")
    assert "p1" in rep.failed and not rep.archived
    assert idx.data == {}


def test_remote_failure_reported(env):
    home, _ = env
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1")
    rep = A.sync(home, A.Index(home / "idx.json"), lambda c, d: (255, "", "ssh: connect timeout"), host="mac")
    assert "p1" in rep.failed and "255" in rep.failed["p1"]


def test_codex_session_uses_meta_cwd(env):
    home, nas = env
    d = home / ".codex" / "sessions" / "2026" / "10" / "17"
    d.mkdir(parents=True)
    (d / "rollout-x.jsonl").write_text(json.dumps({"type": "session_meta",
                                                   "payload": {"id": "cx1", "cwd": f"{home}/Personal/Gideon"}}) + "\n")
    rep = A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="mac")
    assert rep.archived and (nas / A.NAS_ROOT / "codex/mac/.codex/sessions/2026/10/17/rollout-x.jsonl").exists()


def test_find_gives_resume_command(env):
    home, nas = env
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "abc123", "讨论 Tesla 播报")
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="mac")
    hits = A.find(home, A.Index(home / "idx.json"), "tesla")
    assert hits[0]["session_id"] == "abc123"
    assert hits[0]["resume"] == f"cd {home}/Personal/Gideon && claude --resume abc123"
    assert hits[0]["nas"].startswith("nas:~/transcripts/personal/claude/mac/")


def test_work_dirs_skipped_without_reading(env, monkeypatch):
    home, _ = env
    claude_session(home, ".claude_all", f"{home}/Work/acme", "w1")
    monkeypatch.setattr(A, "_claude_meta", lambda p: (_ for _ in ()).throw(AssertionError("must not read work sessions")))
    ss = A.discover(home)
    assert ss[0].hint == A.WORK


def _res(data, ok=True):
    from types import SimpleNamespace
    return SimpleNamespace(ok=ok, data=data, summary=lambda: "all three tiers failed")


def test_find_matches_body_keyword_personal_only(env):
    # Red if: a body keyword does not find the personal session, or a work session body is read
    home, _ = env
    f = claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1", "你好")
    with f.open("a") as fh:      # keyword only appears later in the body, not in title / dir
        fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "家里路由器 mikrotik 怎么配"}}) + "\n")
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p2", "别的话题")
    claude_session(home, ".claude_all", f"{home}/Work/acme", "w1", "mikrotik 工作里也提了")
    hits = A.find(home, A.Index(home / "idx.json"), "mikrotik")
    assert [h["session_id"] for h in hits] == ["p1"] and "mikrotik" in hits[0]["match"]
    assert A.find(home, A.Index(home / "idx.json"), "mikrotik", body=False) == []


def test_distill_dedups_and_tags_source(env):
    from gideon.sessions import distill as D
    home, _ = env
    long = "我的口径是家里的提醒一律只发给 Sam 不发给孩子。" * 12
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1", long)
    claude_session(home, ".claude_all", f"{home}/Work/acme", "w1", long)
    calls = []

    def fake(task):
        calls.append(task)
        return _res({"candidates": [
            {"title": "提醒只发给 Sam", "summary": "家里的提醒一律只发给 Sam,不发给孩子", "kind": "preference"},
            {"title": "", "summary": "坏条目"}]})
    sdir = home / "st"
    rep = D.distill(home, sdir, run_agent_fn=fake, cards=[])
    assert len(calls) == 1 and [a["session_id"] for a in rep["added"]] == ["p1"]   # work sessions are not distilled
    rows = D.load_candidates(sdir / "candidates.jsonl")
    assert rows[0]["session_id"] == "p1"
    # watermark: no growth -> no re-distill; dedup: same candidate from another session is dropped
    assert D.distill(home, sdir, run_agent_fn=fake, cards=[])["sessions"] == 0
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p2", long + "x")
    rep = D.distill(home, sdir, run_agent_fn=fake, cards=[])
    assert rep["added"] == [] and rep["duplicates"][0]["of"] == "candidate:p1"
    # duplicate of a knowledge card
    from types import SimpleNamespace
    card = SimpleNamespace(expert="gideon-dev", slug="s", title="提醒只发给 Sam", summary="家里的提醒一律只发给 Sam")
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p3", long + "yy")
    rep = D.distill(home, home / "st2", run_agent_fn=fake, cards=[card])
    assert rep["duplicates"][0]["of"] == "knowledge:gideon-dev/s"


def test_distill_failure_keeps_session_retriable(env):
    from gideon.sessions import distill as D
    home, _ = env
    claude_session(home, ".claude_all", f"{home}/Personal/Gideon", "p1", "我说的话很长很长。" * 40)
    rep = D.distill(home, home / "st", run_agent_fn=lambda t: _res(None, ok=False), cards=[])
    assert "p1" in rep["failed"]
    assert D.distill(home, home / "st", run_agent_fn=lambda t: _res({"candidates": []}), cards=[])["sessions"] == 1


# ---- bl-cd56990b: personal projects and external repos, Gideon's own session dirs, copies already on the NAS ----

def codex_session(home: Path, codex_home: str, cwd: str, sid: str, sub: str = "sessions") -> Path:
    d = home / codex_home / sub / "2026" / "12" / "24"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"rollout-2026-12-24T00-00-00-{sid}.jsonl"
    f.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": cwd}}) + "\n")
    return f


PERSONAL_CWDS = [
    "Work/Auto/model_accounts", "Work/Auto/model_accounts/src", "Work/Auto/local_llm", "Work/Auto/agent-dev-harness",
    "Work/Auto/wt-accounts-dev-20261210-1032-q-x", "Work/Auto/wt-llm-dev-20261215-q-y",
    "Work/Auto/wt-oss-dev-20261216-q-z/core", ".local/state/gideon/worktrees/bl-0123abcd", "Work/android",
    "Work/android/auto_checkin",
]
COMPANY_CWDS = [
    "Work/Auto/dev_harness", "Work/Auto/wt-autodev-20261024-2255-local-llm", "Work/Auto/model_accounts2",
    "Work/Auto/local_llm-notes", "Work/acme", "Work/androidx", "Work/scripts/telegram", "code/pods/p1", "Work",
]


@pytest.mark.parametrize("rel", PERSONAL_CWDS)
def test_personal_projects_are_personal(env, rel):
    # Red if: the three external repos (main clone / old dispatch worktree), a dispatch worktree or the rusty check-in project count as company repo or unknown
    home, _ = env
    assert A.classify(f"{home}/{rel}", home) == A.PERSONAL


@pytest.mark.parametrize("rel", COMPANY_CWDS)
def test_company_dirs_stay_work(env, rel):
    # Red if: a company repo (or one whose name merely looks like a personal project) is classified personal
    home, _ = env
    assert A.classify(f"{home}/{rel}", home) == A.WORK


def test_dispatch_worktrees_on_scratch_disk_are_personal(env):
    # Red if: a dispatch worktree on an external disk (not under home) yields unknown; or any subdirectory of worktrees/ counts
    home, _ = env
    assert A.classify("/Volumes/Models/gideon/worktrees/bl-cd56990b", home) == A.PERSONAL
    assert A.classify("/Volumes/Models/gideon/worktrees/bl-cd56990b/src", home) == A.PERSONAL
    assert A.classify("/Volumes/Models/gideon/worktrees/other", home) == A.UNKNOWN
    assert A.classify("/Volumes/Models/gideon/tmp", home) == A.UNKNOWN


def test_current_git_worktrees_of_external_repo_are_personal(env):
    # Red if: a hand-made worktree of an external repo opened elsewhere (name has no prefix) is not recognised
    home, _ = env
    repo = home / "Work" / "Auto" / "model_accounts"
    repo.mkdir(parents=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    wt = home / "Work" / "Auto" / "ma-hotfix"
    subprocess.run([*git, "worktree", "add", "-q", str(wt)], check=True)
    claude_session(home, ".claude_all", str(wt), "hot")
    roots = SC.personal_roots(home)
    assert roots.matches(str(wt)) and not roots.matches(str(home / "Work" / "Auto" / "other"))
    [s] = A.discover(home)
    assert s.hint == "" and A.classify(s.cwd, home, hint=s.hint, roots=roots) == A.PERSONAL


def test_cleared_legacy_prefix_still_recognized(env, tmp_path):
    # Red if: after the dev-harness handover empties legacy_prefix in extrepos.toml, sessions of old worktrees count as company again
    home, _ = env
    shutil.copytree(ROOT / "config", tmp_path / "cfg")
    p = tmp_path / "cfg" / "extrepos.toml"
    p.write_text(re.sub(r'legacy_prefix = "wt-[^"]*"', 'legacy_prefix = ""', p.read_text(encoding="utf-8")),
                 encoding="utf-8")
    roots = SC.personal_roots(home, config_dir=tmp_path / "cfg")
    assert roots.matches(f"{home}/Work/Auto/wt-accounts-dev-20261210-q")


def test_unreadable_extrepo_registry_is_an_error(env, tmp_path):
    # Red if: a broken registry is read as "no external repos", silently stopping the archive
    home, _ = env
    shutil.copytree(ROOT / "config", tmp_path / "cfg")
    (tmp_path / "cfg" / "extrepos.toml").write_text("[[repo]\n", encoding="utf-8")
    with pytest.raises(Exception, match="extrepos"):
        SC.personal_roots(home, config_dir=tmp_path / "cfg")


def test_sync_covers_repos_private_homes_and_every_codex_home(env):
    # Red if: dispatch session dirs / .codex_a etc. are not scanned; company repo sessions are shipped
    home, nas = env
    repo = f"{home}/Work/Auto/model_accounts"
    claude_session(home, ".claude_all", repo, "main")
    claude_session(home, ".local/state/gideon/agents/claude-home/dispatch",
                   "/Volumes/Models/gideon/worktrees/bl-0123abcd", "disp", sidecar=True)
    claude_session(home, ".local/state/gideon/agents/claude-home/ask/claude",
                   f"{home}/.local/state/gideon/worktrees/bl-0123abcd", "ask1")
    claude_session(home, ".local/state/gideon/agents/claude-home/claude",
                   f"{home}/.local/state/gideon/agents/work/sysbot-1", "bot1")
    claude_session(home, ".claude_all", f"{home}/Work/Auto/dev_harness", "co1")
    codex_session(home, ".codex_a", repo, "alex")
    codex_session(home, ".codex_b", repo, "arch", sub="archived_sessions")
    codex_session(home, ".local/state/gideon/dispatch/codex-home/r1", repo, "cxd")
    codex_session(home, ".codex_seat", f"{home}/Work/Auto/dev_harness", "co2")
    rep = A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert not rep.failed and rep.work == 2 and len(rep.unknown) == 1
    got = {p.name for p in (nas / A.NAS_ROOT).rglob("*.jsonl")}
    assert {"main.jsonl", "disp.jsonl", "agent-1.jsonl", "ask1.jsonl"} <= got
    assert {n.rsplit("-", 1)[-1] for n in got if n.startswith("rollout-")} == {"alex.jsonl", "arch.jsonl", "cxd.jsonl"}
    assert not {"co1.jsonl", "bot1.jsonl"} & got
    assert (nas / A.NAS_ROOT / "claude/friday/.local/state/gideon/agents/claude-home/dispatch/projects").is_dir()


def test_find_resume_for_private_home_sets_config_dir(env):
    home, _ = env
    prof = ".local/state/gideon/agents/claude-home/dispatch"
    claude_session(home, prof, "/Volumes/Models/gideon/worktrees/bl-0123abcd", "disp", "派活里的话题")
    [hit] = A.find(home, A.Index(home / "idx.json"), "disp")
    assert f"CLAUDE_CONFIG_DIR={home / prof} claude --resume disp" in hit["resume"]


def _nas_file(nas: Path, side: str, home: Path, local: Path, data: bytes, suffix: str = "") -> Path:
    f = nas / "transcripts" / side / "claude" / "friday" / (str(local.relative_to(home)) + suffix)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
    return f


def _one(env, data: bytes = b"") -> tuple[Path, Path, Path]:
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Work/Auto/model_accounts", "s1")
    if data:
        p.write_bytes(p.read_bytes() + data)
    return home, nas, p


@pytest.mark.parametrize("side", ["work", "personal"])
def test_identical_copy_on_nas_is_not_resent(env, side):
    # Red if: content dev-harness already archived is shipped again into personal
    home, nas, p = _one(env)
    there = _nas_file(nas, side, home, p, p.read_bytes())
    run = local_runner(nas)
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, run, host="friday")
    assert rep.already == 1 and not run.uploads() and not rep.archived and not rep.failed
    assert idx.data[str(p)]["dest"] == str(there.relative_to(nas)) and idx.data[str(p)]["sha256"] == A.sha256(p)
    assert len(list(nas.rglob("s1.jsonl"))) == 1


@pytest.mark.parametrize("side", ["work", "personal"])
def test_larger_copy_on_nas_is_kept(env, side):
    # Red if: the bigger NAS copy (local was compacted / truncated) is overwritten by the smaller local one, or the small one is shipped again
    home, nas, p = _one(env)
    big = p.read_bytes() + b'{"more":1}\n'
    there = _nas_file(nas, side, home, p, big)
    run = local_runner(nas)
    rep = A.sync(home, A.Index(home / "idx.json"), run, host="friday")
    assert rep.kept_larger == 1 and not run.uploads() and there.read_bytes() == big


def test_grown_session_is_uploaded_over_smaller_copies(env):
    # Red if: a smaller old copy on the NAS blocks the new content; or work is written
    home, nas, p = _one(env, b'{"new":1}\n')
    old = p.read_bytes()[:-10]
    work = _nas_file(nas, "work", home, p, old)
    personal = _nas_file(nas, "personal", home, p, old)
    rep = A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert rep.archived and personal.read_bytes() == p.read_bytes()
    assert work.read_bytes() == old


def test_diverged_smaller_file_is_saved_aside(env):
    # Red if: content diverged and the bigger one in personal is overwritten, or the local one is not saved at all
    home, nas, p = _one(env)
    big = b"x" * (p.stat().st_size + 50)
    there = _nas_file(nas, "personal", home, p, big)
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, local_runner(nas), host="friday")
    alt = there.parent / "s1.jsonl.gideon-alt"
    assert there.read_bytes() == big and alt.read_bytes() == p.read_bytes()
    assert rep.diverged == [str(alt.relative_to(nas))] and idx.data[str(p)]["dest"] == str(alt.relative_to(nas))
    again = A.sync(home, A.Index(home / "fresh.json"), local_runner(nas), host="friday")     # a lost watermark doesn't re-ship either
    assert again.already == 1 and not again.diverged


def test_larger_alt_copy_is_not_overwritten_either(env):
    home, nas, p = _one(env)
    big = b"x" * (p.stat().st_size + 50)
    there = _nas_file(nas, "personal", home, p, big)
    alt = _nas_file(nas, "personal", home, p, big, suffix=".gideon-alt")
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert there.read_bytes() == big and alt.read_bytes() == big
    [saved] = there.parent.glob("s1.jsonl.gideon-alt-*")
    assert saved.read_bytes() == p.read_bytes()


def test_probe_failure_uploads_nothing(env):
    # Red if: files are shipped without seeing the NAS state (would overwrite bigger ones)
    home, _, _ = _one(env)
    calls = []

    def run(cmd, data):
        calls.append(cmd)
        return 1, "", "wc: permission denied"
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, run, host="friday")
    assert "s1" in rep.failed and idx.data == {} and len(calls) == 1


def test_appended_while_uploading_still_verifies_and_resends_next_round(env):
    # Red if: a session being written is read twice (hash, then pack), mismatches and reports failure daily; or appended content counts as archived
    home, nas, p = _one(env)
    inner = local_runner(nas)

    def run(cmd, data):
        if "tar -xf" not in cmd:
            with p.open("a") as fh:
                fh.write('{"type":"assistant"}\n')
        return inner(cmd, data)
    rep = A.sync(home, A.Index(home / "idx.json"), run, host="friday")
    assert not rep.failed and rep.archived
    rep = A.sync(home, A.Index(home / "idx.json"), inner, host="friday")
    assert rep.archived and (nas / A.NAS_ROOT / "claude/friday" / p.relative_to(home)).read_bytes() == p.read_bytes()


def test_many_attachments_are_sent_in_batches(env, monkeypatch):
    # Red if: batching skips files / misses watermarks
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Personal/Gideon", "s1", sidecar=True)
    for i in range(4):
        (p.with_suffix("") / f"t{i}.txt").write_text(f"r{i}")
    monkeypatch.setattr(A, "BATCH_FILES", 2)
    run = local_runner(nas)
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, run, host="friday")
    assert len(run.uploads()) == 3 and len(idx.data) == 6 and "6 files" in rep.archived[0]


def test_symlink_in_attachments_is_not_uploaded(env, tmp_path):
    # Red if: a symlink in the companion dir is followed and ships a file outside the session to the NAS
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Personal/Gideon", "s1", sidecar=True)
    secret = tmp_path / "secret"
    secret.write_text("token")
    (p.with_suffix("") / "link").symlink_to(secret)
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert not list(nas.rglob("link"))


def test_distill_skips_machine_written_sessions(env):
    # Red if: dispatch task files / external repo dispatch prompts are distilled as Alex's words
    from gideon.sessions import distill as D
    home, _ = env
    long = "这是一段很长的任务书,要求做这做那。" * 20
    claude_session(home, ".claude_all", f"{home}/Work/Auto/wt-accounts-dev-1", "w1", long)
    claude_session(home, ".claude_all", f"{home}/.local/state/gideon/worktrees/bl-0123abcd", "d1", long)
    claude_session(home, ".local/state/gideon/agents/claude-home/dispatch", f"{home}/Personal/Gideon", "d2", long)
    rep = D.distill(home, home / "st", run_agent_fn=lambda t: _res({"candidates": []}), cards=[])
    assert rep["sessions"] == 0


def test_second_concurrent_sync_does_nothing(env):
    # Red if: manual and scheduled rounds overlap and the slower one overwrites the bigger copy just written with an old snapshot
    home, nas, _ = _one(env)
    run = local_runner(nas)
    with (home / "idx.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rep = A.sync(home, A.Index(home / "idx.json"), run, host="friday")
    assert rep.busy and not run.calls and rep.as_dict()["skipped_another_run"]
    assert A.sync(home, A.Index(home / "idx.json"), run, host="friday").archived


def test_watermark_is_reread_after_taking_the_lock(env):
    # Red if: the old watermark read before starting is used after taking the lock, overwriting the previous round's
    home, nas, p = _one(env)
    stale = A.Index(home / "idx.json")
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    run = local_runner(nas)
    rep = A.sync(home, stale, run, host="friday")
    assert rep.skipped == 1 and not run.calls and str(p) in stale.data


def test_symlinked_transcript_and_attachment_dir_are_not_followed(env, tmp_path):
    # Red if: the main jsonl or the companion dir itself is a symlink and files outside the session dir are shipped
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Personal/Gideon", "s1")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("token")
    p.with_suffix("").symlink_to(outside, target_is_directory=True)
    (p.parent / "linked.jsonl").symlink_to(outside / "secret.txt")
    codex = home / ".codex" / "sessions"
    codex.mkdir(parents=True)
    (codex / "rollout-linked.jsonl").symlink_to(p)
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert sorted(f.name for f in nas.rglob("*") if f.is_file()) == ["s1.jsonl"]


def test_hashed_alt_copy_is_recognized_when_watermark_is_lost(env):
    # Red if: when both the original name and .gideon-alt are bigger, the hashed copy is re-shipped every time the watermark is lost
    home, nas, p = _one(env)
    big = b"x" * (p.stat().st_size + 50)
    _nas_file(nas, "personal", home, p, big)
    _nas_file(nas, "personal", home, p, big, suffix=".gideon-alt")
    A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    run = local_runner(nas)
    rep = A.sync(home, A.Index(home / "fresh.json"), run, host="friday")
    assert rep.already == 1 and not run.uploads()


def test_resume_points_at_non_default_codex_home(env):
    home, _ = env
    codex_session(home, ".codex_a", f"{home}/Personal/Gideon", "alex")
    codex_session(home, ".codex", f"{home}/Personal/Gideon", "plain")
    hits = {h["session_id"]: h["resume"] for h in A.find(home, A.Index(home / "idx.json"), "personal")}
    assert hits["alex"] == f"CODEX_HOME={home / '.codex_a'} codex resume alex"
    assert hits["plain"] == "codex resume plain"


def test_missing_extrepo_registry_is_an_error(env, tmp_path):
    # Red if: a missing extrepos.toml is read as "no external repos", silently stopping the archive
    home, _ = env
    shutil.copytree(ROOT / "config", tmp_path / "cfg")
    (tmp_path / "cfg" / "extrepos.toml").unlink()
    with pytest.raises(Exception, match="no repos in"):
        SC.personal_roots(home, config_dir=tmp_path / "cfg")


def test_distill_survives_excluded_session_vanishing(env, monkeypatch):
    # Red if: a session due to be skipped expires before sorting and the whole distill round hits FileNotFoundError
    from gideon.sessions import distill as D
    home, _ = env
    gone = codex_session(home, ".codex", f"{home}/Personal/Gideon", "cx")
    real = A.discover

    def discover(*a, **k):
        out = real(*a, **k)
        gone.unlink()
        return out
    monkeypatch.setattr(A, "discover", discover)
    assert D.distill(home, home / "st", run_agent_fn=lambda t: _res({"candidates": []}), cards=[])["sessions"] == 0


def test_checkout_without_git_dir_does_not_pull_in_parent_repo(env):
    # Red if: an external repo dir without .git lets git walk up and treat the parent (company) repo and its worktrees as personal
    home, _ = env
    parent = home / "Work" / "Auto"
    (parent / "model_accounts").mkdir(parents=True)
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(parent), "init", "-q"], check=True)
    assert SC.git_worktrees(parent / "model_accounts") == []
    assert not SC.personal_roots(home).matches(str(parent / "dev_harness"))


def test_worktrees_under_work_are_still_read(env):
    # Red if: with scratch_root under ~/Work, a dispatch session is treated as company without reading cwd
    roots = SC.Roots(worktrees=("/u/Work/scratch/worktrees",))
    assert roots.maybe_key(A.encode("/u/Work/scratch/worktrees/bl-0123abcd"))
    assert not roots.maybe_key(A.encode("/u/Work/acme"))


def test_all_candidate_names_larger_means_no_overwrite(env):
    # Red if: with the original, .gideon-alt and hashed names all bigger, the last one is still overwritten
    home, nas, p = _one(env)
    big = b"x" * (p.stat().st_size + 50)
    for suffix in ("", ".gideon-alt", f".gideon-alt-{A.sha256(p)[:8]}"):
        _nas_file(nas, "personal", home, p, big, suffix=suffix)
    idx = A.Index(home / "idx.json")
    rep = A.sync(home, idx, local_runner(nas), host="friday")
    assert "s1" in rep.failed and idx.data == {}
    assert all(f.read_bytes() == big for f in nas.rglob("s1.jsonl*"))


def test_alt_name_does_not_swallow_a_real_attachment(env):
    # Red if: the fallback name collides with a real attachment in the same batch and one is silently lost
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Personal/Gideon", "s1", sidecar=True)
    real = p.with_suffix("") / "r"
    real.write_text("aaa")
    (p.with_suffix("") / "r.gideon-alt").write_text("a-real-attachment")
    there = nas / "transcripts/personal/claude/friday" / real.relative_to(home)
    there.parent.mkdir(parents=True)
    there.write_text("zzzzzzzzzz")
    rep = A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert not rep.failed and there.read_text() == "zzzzzzzzzz"
    assert (there.parent / "r.gideon-alt").read_text() == "a-real-attachment"
    assert [f.read_text() for f in there.parent.glob("r.gideon-alt-*")] == ["aaa"]


def test_attachment_name_with_tab_is_skipped(env):
    # Red if: a filename with a tab makes the comparison miss the same file on the NAS and unpacking overwrites the bigger one
    home, nas = env
    p = claude_session(home, ".claude", f"{home}/Personal/Gideon", "s1", sidecar=True)
    (p.with_suffix("") / "odd\t").write_text("x")
    rep = A.sync(home, A.Index(home / "idx.json"), local_runner(nas), host="friday")
    assert not rep.failed and not [f for f in nas.rglob("*") if f.name.startswith("odd")]
