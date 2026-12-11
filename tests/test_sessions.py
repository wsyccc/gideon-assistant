# -*- coding: utf-8 -*-
"""Personal session archive: classification, personal-only shipping, archived only after SHA256 verification,
incremental, never deletes sources.

The "NAS" is simulated with a local temp dir + bash: tar extraction and sha256 really run, just without ssh.
Session texts are Chinese user input by design.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gideon.sessions import archive as A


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
    return run


def claude_session(home: Path, profile: str, cwd: str, sid: str, text: str = "你好", sidecar: bool = False) -> Path:
    enc = cwd.replace("/", "-").replace(".", "-")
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
    assert rep.skipped == 1 and not rep.archived and len(run.calls) == 1   # unchanged -> not shipped
    with p.open("a") as fh:
        fh.write('{"type":"assistant"}\n')
    rep = A.sync(home, A.Index(home / "idx.json"), run, host="mac")
    assert len(rep.archived) == 1 and len(run.calls) == 2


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
