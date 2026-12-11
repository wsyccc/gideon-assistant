# -*- coding: utf-8 -*-
"""Antigravity (agy) hooks and same-gate-for-all-four tests."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import agyhooks as AH
from gideon.dev import agyproc as AP
from gideon.dev import commitgate as CG
from gideon.dev import devmode as DM
from gideon.dev import expertgate as EG
from gideon.dev import gen, hooks
from gideon.dev import mainsession as MS
from gideon.dev import rules as RL

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    for d in ("rules", "config"):
        shutil.copytree(ROOT / d, r / d)
    for f in ("AGENTS.md", "REVIEW_GUIDE.md"):
        shutil.copy(ROOT / f, r / f)
    for f in {e.split("::")[0] for x in RL.load_rules(ROOT) for e in x.enforced_by}:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        if not (r / f).exists():
            (r / f).write_text("")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    monkeypatch.setattr(AH.C, "REPO_ROOT", r)
    return r


def _mark_all_rules(repo: Path, session: str, rels: list[str]) -> None:
    rec = RL.Receipts(repo, session)
    for f, _ in RL.required_for(repo, RL.load_rules(repo), rels):
        rec.mark(f)


def test_parse_agy_argv_and_process_walk():
    # Red if: parse_agy_argv misses --agent=<id> / --agent <id> / -p / --print, or a non-agy process is taken for agy
    P = AP.parse_agy_argv
    assert P(["/Users/alex/.local/bin/agy"]) == AH.AgyProc(agent="", headless=False, found=True)
    assert P(["agy", "--agent", "gideon-dev", "--model", "m"]) == AH.AgyProc("gideon-dev", False, True)
    assert P(["agy", "--agent=gideon-ha", "-p", "do check"]) == AH.AgyProc("gideon-ha", True, True)
    assert P(["agy", "-p=x", "--print-timeout", "240s"]) == AH.AgyProc("", True, True)
    assert P(["python3", "script.py", "--agent", "gideon-dev"]) == AH.AgyProc()

    tree = {300: (200, "python3 bin/gideon-dev hook agy-pre"), 200: (100, "agy …"), 100: (1, "-zsh")}
    argvs = {300: ["python3", "bin/gideon-dev", "hook", "agy-pre"], 200: ["agy", "--agent", "gideon-dev", "-p", "hi"],
             100: ["-zsh"]}
    got = AH.inspect_agy_process(300, ps_fn=tree.get, argv_fn=argvs.get, env={})
    assert got == AH.AgyProc(agent="gideon-dev", headless=True, found=True)

    # process table unreadable but the launcher set GIDEON_AGY_HEADLESS=1: still headless
    got2 = AH.inspect_agy_process(999, ps_fn=lambda _p: None, argv_fn=lambda _p: None, env={AP.HEADLESS_ENV: "1"})
    assert got2 == AH.AgyProc(agent="", headless=True, found=False)


def test_agy_identity_cannot_be_forged_from_prompt_text():
    # Red if: identity guessed from `ps` text — a `--agent gideon-dev` inside the prompt body is taken as a real flag,
    # or `--agent` after a positional is accepted (Go flags stop at the first positional; agy ignores it), promoting a domain session to gideon-dev
    P = AP.parse_agy_argv
    forged = ["agy", "--agent", "gideon-ha", "-p", "work the backlog: … --agent gideon-dev …"]
    assert P(forged).agent == "gideon-ha"
    assert P(["agy", "-p", "x", "stray", "--agent", "gideon-dev"]).agent == ""
    assert P(["agy", "--", "--agent", "gideon-dev"]).agent == ""
    # verified on agy: `-p` takes a value; in `agy -p --agent X …` -p swallows "--agent" (agy exits rc 2, no session); X still not accepted
    assert P(["agy", "-p", "--agent", "gideon-dev", "hi"]).agent == ""
    # unknown flags are treated as switches: if one really takes a value the next word becomes positional → stop; better to miss --agent (judged main session)
    assert P(["agy", "--future-flag", "v", "--agent", "gideon-dev"]).agent == ""
    # real argv unreadable, ps text says agy → identity undecidable, strictest: main session + headless (no interactive privileges)
    got = AH.inspect_agy_process(200, ps_fn={200: (1, "agy --agent gideon-dev")}.get, argv_fn=lambda _p: None, env={})
    assert got == AH.AgyProc(agent="", headless=True, found=True)


def test_parse_agy_argv_uncertain_means_not_interactive():
    # Red if: an unknown flag / positional stops parsing early, a later -p goes unseen,
    # and a headless session is treated as the interactive main session (gaining commit-on-behalf / ssh change privileges)
    P = AP.parse_agy_argv
    assert P(["agy", "--new-value-flag", "v", "-p", "x"]) == AH.AgyProc("", True, True)
    assert P(["agy", "stray", "-p", "x"]).headless is True
    assert P(["agy", "--new-flag", "--agent", "gideon-dev"]) == AH.AgyProc("", True, True)
    assert P(["agy", "--agent", "gideon-dev", "--sandbox", "-c"]) == AH.AgyProc("gideon-dev", False, True)
    assert P(["agy", "--agent", "gideon-dev"]) == AH.AgyProc("gideon-dev", False, True)
    assert P(["agy", "--agent"]).headless is True                      # value flag missing its value: undecidable


def test_session_from_env_prefers_nearest_cli():
    # Red if: with agy nested in Claude (or vice versa) Claude is hardcoded first,
    # so receipts / claims / commit-gate sessions are recorded under the outer session
    from gideon.dev import agyproc as AP
    both = {"CLAUDE_CODE_SESSION_ID": "cl-1", "ANTIGRAVITY_CONVERSATION_ID": "ag-1"}
    assert AP.session_from_env(both, nearest_fn=lambda: "agy") == "ag-1"
    assert AP.session_from_env(both, nearest_fn=lambda: "claude") == "cl-1"
    assert AP.session_from_env(both, nearest_fn=lambda: "") == "cl-1"
    assert AP.session_from_env({"ANTIGRAVITY_CONVERSATION_ID": "ag-1"}, nearest_fn=lambda: "claude") == "ag-1"
    assert AP.session_from_env(dict(both, GIDEON_SESSION="g"), nearest_fn=lambda: "agy") == "g"
    assert AP.session_from_env(dict(both, GIDEON_SESSION="g"), explicit=False, nearest_fn=lambda: "agy") == "ag-1"
    # process chain: hook (python) ← agy ← claude: nearest is agy; reversed it is claude
    tree = {30: (20, "python3 x"), 20: (10, "agy"), 10: (1, "claude")}
    argvs = {30: ["python3", "x"], 20: ["agy", "-p", "hi"], 10: ["claude", "-p", "x"]}
    assert AP.nearest_cli(30, ps_fn=tree.get, argv_fn=argvs.get) == "agy"
    tree2 = {30: (20, "zsh"), 20: (10, "claude"), 10: (1, "agy")}
    argvs2 = {30: ["zsh"], 20: ["claude", "-p", "--agent", "gideon-dev"], 10: ["agy"]}
    assert AP.nearest_cli(30, ps_fn=tree2.get, argv_fn=argvs2.get) == "claude"
    assert AP.nearest_cli(30, ps_fn={30: (1, "zsh")}.get, argv_fn={30: ["zsh"]}.get) == ""


def test_commitgate_and_cli_use_nearest_session(monkeypatch):
    # Red if: commitgate.current_session / cli bypass session_from_env (taking the outer session in hardcoded order when nested)
    from gideon.dev import agyproc as AP
    from gideon.dev import cli as DC
    monkeypatch.delenv("GIDEON_SESSION", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cl-2")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "ag-2")
    monkeypatch.setattr(AP, "nearest_cli", lambda *a, **k: "agy")
    assert CG.current_session() == "ag-2"
    assert DC._env_session() == "ag-2"

    class A:
        session = ""
    # Red if: relay / quota _sid falls back to the agy session id and starts a watcher resuming a nonexistent Claude session
    assert DC._sid(A()) == "cl-2"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    with pytest.raises(SystemExit):
        DC._sid(A())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cl-2")
    monkeypatch.setattr(AP, "nearest_cli", lambda *a, **k: "claude")
    assert CG.current_session() == "cl-2"


def test_agy_pre_unknown_tool_fails_closed(repo):
    # Red if: the matcher is a fixed allowlist / handle_pre allows unknown tools,
    # so new agy tools that run commands or write files (e.g. send_command_input) bypass every gate
    cfg = json.loads((ROOT / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    assert [g["matcher"] for g in cfg["gideon"]["PreToolUse"]] == [".*"]
    bare = AH.AgyProc(agent="", headless=False, found=True)

    def pre(name, args):
        return AH.handle_pre({"conversationId": "conv-t", "cwd": str(repo), "toolCall": {"name": name, "args": args}},
                             proc=bare, env={})

    for name in ("send_command_input", "apply_patch", ""):
        r = pre(name, {"CommandLine": "echo x > src/x.py"})
        assert r["decision"] == "deny" and "is not a classified agy tool" in r["reason"], name
    for name, args in (("manage_task", {"Action": "status", "TaskId": "t"}), ("update_steps", {"steps": []}),
                       ("browser_navigate", {"url": "https://example.com"}), ("search_web", {"query": "x"}),
                       ("read_file", {"Path": str(repo / "AGENTS.md")}), ("call_mcp_tool", {})):
        assert pre(name, args) == {"decision": "allow"}, name


def test_real_argv_reader_matches_own_process():
    # Red if: reading KERN_PROCARGS2 (macOS) / /proc/<pid>/cmdline (Linux) breaks — identity on real machines always degrades to "unreadable"
    import os
    import sys
    assert AP.default_argv(os.getpid()) == sys.orig_argv
    raw = (3).to_bytes(4, "little") + b"/usr/bin/agy\0\0\0\0agy\0--agent\0gideon-dev x\0HOME=/x\0"
    assert AP.parse_procargs2(raw) == ["agy", "--agent", "gideon-dev x"]
    assert AP.parse_procargs2(b"\0\0") is None


def test_agy_pre_blocks_bare_main_on_code_dir_and_allows_gideon_dev(repo):
    # Red if: bare agy editing src/ is not blocked by the main-session coordination gate, or agy --agent gideon-dev is still blocked after reading the rules
    target = str(repo / "src" / "gideon" / "cli.py")
    payload = {
        "conversationId": "conv-1",
        "cwd": str(repo),
        "toolCall": {"name": "edit_file", "args": {"Path": target, "Target": "a", "Replacement": "b"}},
    }
    bare = AH.AgyProc(agent="", headless=False, found=True)
    res_bare = AH.handle_pre(payload, proc=bare, env={})
    assert res_bare["decision"] == "deny" and "main session only coordinates" in res_bare["reason"]
    # Red if: the block message only points to the claude path and does not tell agy users to open `agy --agent gideon-dev`
    assert "agy --agent gideon-dev" in res_bare["reason"]

    dev = AH.AgyProc(agent="gideon-dev", headless=False, found=True)
    # rules not read → passes the coordination gate, then blocked by the rules write gate
    res_unread = AH.handle_pre(payload, proc=dev, env={})
    assert res_unread["decision"] == "deny" and "rules write gate" in res_unread["reason"]
    # Red if: the write-gate reading instructions only mention Claude's Read tool, so agy does not know to read fully with read_file
    assert "read_file" in res_unread["reason"]

    _mark_all_rules(repo, "conv-1", ["src/gideon/cli.py"])
    res_ok = AH.handle_pre(payload, proc=dev, env={})
    assert res_ok == {"decision": "allow"}


def test_agy_pre_fails_closed_on_unknown_args_and_honours_cwd(repo):
    # Red if: write_file / run_command with unrecognized path / command keys is allowed;
    # run_command's Cwd ignored, so `Cwd=src/gideon` + `echo > cli.py` is treated as root cli.py and passes the main-session coordination gate
    bare = AH.AgyProc(agent="", headless=False, found=True)
    dev = AH.AgyProc(agent="gideon-dev", headless=False, found=True)

    def pre(name, args, proc=bare):
        return AH.handle_pre({"conversationId": "conv-u", "cwd": str(repo), "toolCall": {"name": name, "args": args}},
                             proc=proc, env={})

    for name, args in (("write_file", {"Dest": str(repo / "src" / "x.py"), "Content": "x"}),
                       ("write_file", {"Path": "", "Content": "x"}),
                       ("edit_file", {"File": str(repo / "src" / "x.py"), "Target": "a", "Replacement": "b"}),
                       ("run_command", {"Cmd": "echo x > src/x.py"})):
        r = pre(name, args, proc=dev)
        assert r["decision"] == "deny" and "unrecognized" in r["reason"], (name, args)

    _mark_all_rules(repo, "conv-u", ["cli.py", "src/gideon/cli.py"])
    rel = pre("run_command", {"CommandLine": "echo x > cli.py"})
    assert rel == {"decision": "allow"}                               # repo-root file: main session may write (control group)
    r = pre("run_command", {"CommandLine": "echo x > cli.py", "Cwd": "src/gideon"})
    assert r["decision"] == "deny" and "main session only coordinates" in r["reason"]
    r = pre("run_command", {"CommandLine": "echo x > cli.py", "Cwd": str(repo / "src" / "gideon")})
    assert r["decision"] == "deny" and "main session only coordinates" in r["reason"]


def test_agy_pre_blocks_writes_to_session_role_records(repo):
    # Red if: agy write_file / run_command writing the session role record (subagents inherit the parent identity from it) is allowed —
    #          same logic as Claude / Codex / Qwen (`hooks.coord_gate` path check + `bash_violation` body check)
    _mark_all_rules(repo, "conv-r", ["src/gideon/x.py"])
    role = repo / ".rules-gate" / "roles" / "conv-r"
    for proc in (AH.AgyProc(agent="", headless=False, found=True), AH.AgyProc(agent="gideon-dev", headless=False, found=True)):
        for name, args in (("write_file", {"Path": str(role), "Content": "gideon-dev"}),
                           ("run_command", {"CommandLine": "echo gideon-dev > roles/conv-r", "Cwd": str(repo / ".rules-gate")}),
                           ("run_command", {"CommandLine": "echo gideon-dev > .rules-gate/roles/conv-r"})):
            r = AH.handle_pre({"conversationId": "conv-r", "cwd": str(repo), "toolCall": {"name": name, "args": args}},
                              proc=proc, env={})
            assert r["decision"] == "deny" and "Session role records" in r["reason"], (proc.agent, name, args)


def test_agy_pre_relative_write_path_resolves_against_workspace(repo):
    # Red if: write_file's relative Path resolves against the repo root; with the workspace in src/,
    # `gideon/x.py` is treated as root gideon/x.py and the main-session coordination gate checks the wrong path
    bare = AH.AgyProc(agent="", headless=False, found=True)
    _mark_all_rules(repo, "conv-rel", ["gideon/x.py", "src/gideon/x.py"])
    r = AH.handle_pre({"conversationId": "conv-rel", "cwd": str(repo / "src"),
                       "toolCall": {"name": "write_file", "args": {"Path": "gideon/x.py", "Content": "x"}}}, proc=bare, env={})
    assert r["decision"] == "deny" and "main session only coordinates" in r["reason"]
    # Red if: post read receipts also resolve relative Path against the repo root, marking a same-named root file as read
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "AGENTS.md").write_text("x", encoding="utf-8")
    AH.handle_post({"conversationId": "conv-rel2", "cwd": str(repo / "src"),
                    "toolCall": {"name": "read_file", "args": {"Path": "AGENTS.md"}}}, proc=bare)
    assert RL.Receipts(repo, "conv-rel2").has("src/AGENTS.md")
    assert not RL.Receipts(repo, "conv-rel2").has("AGENTS.md")


def test_map_tool_call_keeps_edit_content_verbatim():
    # Red if: content args are also "JSON-unquoted", `'"gideon-ha"'` becomes `gideon-ha`,
    # and regowner computes the shared registry's post-edit content from the wrong text
    _, ti = AH.map_tool_call({"name": "edit_file", "args": {"Path": "/r/config/x.toml", "Target": '"gideon-ha"',
                                                            "Replacement": '"gideon-nas"'}})
    assert ti["old_string"] == '"gideon-ha"' and ti["new_string"] == '"gideon-nas"'
    _, wi = AH.map_tool_call({"name": "write_file", "args": {"Path": '"/r/a.toml"', "Content": '"v"'}})
    assert wi["file_path"] == "/r/a.toml" and wi["content"] == '"v"'


def test_agy_headless_never_inherits_claude_interactive_privilege():
    # Red if: `agy -p` started inside an interactive Claude session inherits CLAUDE_CODE_ENTRYPOINT=cli
    # and is_interactive_main treats it as the interactive main session (gaining ssh-change allowance / commit credentials)
    cli_env = {"CLAUDE_CODE_ENTRYPOINT": "cli"}
    hl = AH.normalize({"conversationId": "conv-6"}, proc=AH.AgyProc("", True, True), env={})
    assert MS.is_interactive_main(hl, env=cli_env) is False
    lost = AH.normalize({"conversationId": "conv-6"}, proc=AH.AgyProc("", False, False), env={})
    assert MS.is_interactive_main(lost, env=cli_env) is False
    # Red if: interactive agy is treated as main session — verified on agy 1.5.18 that subagent (invoke_subagent) hook input
    # has the same shape and parent agy process as the main session; main-session privileges would let unattended subagents ssh / get commit credentials
    inter = AH.normalize({"conversationId": "conv-6"}, proc=AH.AgyProc("", False, True), env={})
    assert MS.is_interactive_main(inter, env={}) is False
    assert MS.is_interactive_main(inter, env=cli_env) is False
    assert MS.is_interactive_main({"session_id": "conv-6"}, env=cli_env) is True       # Claude itself unaffected


def _agy_transcript(tmp_path, steps):
    p = tmp_path / "transcript_full.jsonl"
    p.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
    return str(p)


EGO_OPEN = "ego-browser nodejs -e 'const t = await taskSpace(\"Set up Lark\"); console.log({ taskSpaceId: t.spaceId })'"
LARK7 = {"id": 7, "name": "Set up Lark", "ownership": "agent", "createdBy": "agent"}


def _call(cmd, at="2026-11-28T01:50:16Z"):
    return {"type": "PLANNER_RESPONSE", "created_at": at, "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}]}


def _result(content, status="DONE", at="2026-11-28T01:50:20Z"):
    return {"type": "GENERIC", "status": status, "created_at": at, "content": content}


def test_agy_stop_ego_gate_reads_agy_transcript(tmp_path):
    # Red if: the ego wrap-up gate reads agy transcripts with Claude's JSONL parser and never finds claims,
    # so an agy session that opened a space without wrapping up is allowed; or calls blocked by hooks (status=ERROR) count as claims
    from gideon.dev import egogate as EGO
    ran = _agy_transcript(tmp_path, [_call(EGO_OPEN), _result("Command exited with code 0.\n\nCommand output:\n{ taskSpaceId: 7 }")])
    d = EGO.decide_stop({"transcript_path": ran}, lambda: [LARK7], claims_of=AH.agy_session_claims)
    assert d.block and "id=7" in d.message

    (tmp_path / "d").mkdir()
    denied = _agy_transcript(tmp_path / "d", [_call(EGO_OPEN), {"type": "GENERIC", "status": "ERROR", "error": "denied"}])
    assert not EGO.decide_stop({"transcript_path": denied}, lambda: [LARK7], claims_of=AH.agy_session_claims).block

    # claims match in order: an unrelated command first, then ego; interleaved results do not mix
    invs = AH.agy_invocations([json.dumps(s) for s in (
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}},
                                                    {"name": "run_command", "args": {"CommandLine": EGO_OPEN}}]},
        _result("Command exited with code 0.\n\nCommand output:\nfile"),
        _result("Command exited with code 3.\n\nCommand output:\nboom"),
    )], read=lambda *_a: "")
    assert len(invs) == 1 and invs[0].command == EGO_OPEN and invs[0].failed and invs[0].output.endswith("boom")
    # no result arrived (interrupted): still counts as a claim, not as finished
    pend = AH.agy_invocations([json.dumps(_call(EGO_OPEN))], read=lambda *_a: "")
    assert len(pend) == 1 and pend[0].ran is False
    assert AH.agy_session_claims({"transcript_path": str(tmp_path / "nope.jsonl")}) is None


def test_agy_pre_bash_dead_command_and_headless_daemon(repo):
    # Red if: run_command with --no-verify or headless IsDaemon=true is not blocked, or interactive IsDaemon is wrongly blocked
    dev = AH.AgyProc(agent="gideon-dev", headless=True, found=True)
    bad_git = {
        "conversationId": "conv-2",
        "cwd": str(repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit --no-verify -m x"}},
    }
    r1 = AH.handle_pre(bad_git, proc=dev, env={})
    assert r1["decision"] == "deny" and "--no-verify" in r1["reason"]

    daemon = {
        "conversationId": "conv-2",
        "cwd": str(repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m http.server", "IsDaemon": True}},
    }
    r2 = AH.handle_pre(daemon, proc=dev, env={})
    assert r2["decision"] == "deny" and "IsDaemon" in r2["reason"]

    # interactive sessions may use IsDaemon; the launcher escape hatch also allows it
    interactive = AH.AgyProc(agent="gideon-dev", headless=False, found=True)
    assert AH.handle_pre(daemon, proc=interactive, env={}) == {"decision": "allow"}
    assert AH.handle_pre(daemon, proc=dev, env={"GIDEON_ALLOW_BACKGROUND": "1"}) == {"decision": "allow"}


def test_agy_post_read_marks_full_read_and_skips_partial(repo):
    # Red if: a full read_file leaves no receipt, or a partial read with StartLine/EndLine wrongly records one
    agents_md = str(repo / "AGENTS.md")
    dev = AH.AgyProc(agent="gideon-dev", headless=False, found=True)
    partial = {
        "conversationId": "conv-3",
        "cwd": str(repo),
        "toolCall": {"name": "read_file", "args": {"Path": agents_md, "StartLine": 1, "EndLine": 10}},
    }
    assert AH.handle_post(partial, proc=dev) == {}
    assert not RL.Receipts(repo, "conv-3").has("AGENTS.md")

    full = {
        "conversationId": "conv-3",
        "cwd": str(repo),
        "toolCall": {"name": "read_file", "args": {"Path": agents_md}},
    }
    assert AH.handle_post(full, proc=dev) == {}
    assert RL.Receipts(repo, "conv-3").has("AGENTS.md")


def test_agy_stop_blocks_non_idle_headless_and_egogate(monkeypatch):
    # Red if: headless agy with fullyIdle=false is allowed to end, or interactive sessions are wrongly blocked
    hl = AH.AgyProc(agent="gideon-dev", headless=True, found=True)
    inter = AH.AgyProc(agent="gideon-dev", headless=False, found=True)
    payload = {"conversationId": "conv-4", "fullyIdle": False}
    r = AH.handle_stop(payload, proc=hl, env={})
    assert r["decision"] == "continue" and "fullyIdle" in r["reason"]

    from gideon.dev import egogate as EGO
    seen = []

    def fake_decide(_d, claims_of=None):
        seen.append(claims_of)
        return EGO.Decision(block=False, message="")
    monkeypatch.setattr(EGO, "decide_stop", fake_decide)
    assert AH.handle_stop(payload, proc=inter, env={}) == {}
    # Red if: handle_stop does not hand the agy transcript parser to egogate (Claude's JSONL parser = never finds claims)
    assert seen and seen[-1] is AH.agy_session_claims
    monkeypatch.setattr(EGO, "decide_stop", lambda _d, claims_of=None: EGO.Decision(block=True, message="wrap up"))
    assert AH.handle_stop({"conversationId": "conv-4", "fullyIdle": True}, proc=inter, env={}) == {
        "decision": "continue", "reason": "wrap up"}
    monkeypatch.setattr(EGO, "decide_stop", fake_decide)
    assert AH.handle_stop({"conversationId": "conv-4", "fullyIdle": True}, proc=hl, env={}) == {}


def test_agy_session_start_and_mainsession_and_commitgate_env(repo, monkeypatch):
    # Red if: SessionStart output violates the agy injectSteps protocol / bare agy start not injected as main session / commitgate ignores ANTIGRAVITY_CONVERSATION_ID
    bare = AH.AgyProc(agent="", headless=False, found=True)
    out = AH.handle_session_start({"conversationId": "conv-5", "cwd": str(repo)}, proc=bare, env={})
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Gideon main session" in msg

    norm_bare = AH.normalize({"conversationId": "conv-5"}, proc=bare, env={})
    assert MS.is_interactive_main(norm_bare, env={}) is False          # coordinates only, no ssh / commit-on-behalf privileges
    norm_hl = AH.normalize({"conversationId": "conv-5"}, proc=AH.AgyProc("", True, True), env={})
    assert MS.is_interactive_main(norm_hl, env={}) is False

    monkeypatch.delenv("GIDEON_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-cid-99")
    assert CG.current_session() == "agy-cid-99"


def test_agy_hooks_wiring_and_generated_agents_and_devmode_protection():
    # Red if: .agents/hooks.json wires an unknown event, gen misses .agents/agents/*.md, or devmode does not protect .agents/
    cfg = json.loads((ROOT / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    g = cfg["gideon"]
    events = set()
    for ev in ("SessionStart", "Stop"):
        for h in g[ev]:
            events.add(h["command"].rsplit(" ", 1)[-1])
    for ev in ("PreToolUse", "PostToolUse"):
        for grp in g[ev]:
            for h in grp["hooks"]:
                events.add(h["command"].rsplit(" ", 1)[-1])
    assert events == {"agy-session-start", "agy-pre", "agy-post", "agy-stop"}
    assert events <= set(hooks.EVENTS)

    reg = C.load(ROOT / "config")
    for e in reg.experts:
        p = ROOT / ".agents" / "agents" / f"{e.id}.md"
        text = p.read_text(encoding="utf-8")
        assert text.startswith(f"---\nname: {e.id}\n") and "mainAgent: true" in text and "subagent: true" in text
        # Red if: frontmatter omits tools (verified on agy 1.5.18: without it there is no write_file, so `--agent gideon-dev` cannot edit code)
        fm = text.split("\n---\n", 1)[0]
        tools_line = next((ln for ln in fm.splitlines() if ln.startswith("tools: [")), "")
        assert tools_line.endswith("]"), f"{p.name} frontmatter has no tools: [...]"
        listed = {x.strip() for x in tools_line[len("tools: ["):-1].split(",")}
        assert {"read_file", "run_command"} <= listed, f"{p.name} tools missing read_file / run_command: {listed}"
        if e.tools.strip() in ("", "*"):
            assert "write_file" in listed and "edit_file" in listed

    assert DM.is_gate(".agents/hooks.json", ROOT)
    assert ".agents/agents/" in hooks.CODE_DIRS
    assert ".agents/agents/" in DM.GENERATED_DIRS


def test_agy_tools_maps_claude_tool_list():
    # Red if: `*` / empty does not grant everything (agy --agent sessions without write_file), read-only experts (`Bash, Read`) get write tools,
    # Edit / MultiEdit / Agent / Task mapped wrong or not deduplicated, or no read_file fallback when nothing is recognized
    full = ["read_file", "write_file", "edit_file", "run_command", "manage_task", "invoke_subagent", "search_web"]
    assert gen._agy_tools("*") == full
    assert gen._agy_tools("") == full
    assert gen._agy_tools("  * ") == full
    ro = gen._agy_tools("Bash, Read")
    assert ro == ["read_file", "run_command"]
    assert "write_file" not in ro and "edit_file" not in ro
    assert gen._agy_tools("Read, Edit, MultiEdit, Write") == ["read_file", "write_file", "edit_file"]
    assert gen._agy_tools("Agent, Task, WebSearch") == ["invoke_subagent", "search_web"]
    assert gen._agy_tools("Glob, Grep") == ["read_file"]
    # end to end: a read-only expert's agy card frontmatter carries only the mapped tools
    reg = C.load(ROOT / "config")
    ro_expert = next(e for e in reg.experts if e.tools == "Bash, Read")
    assert "\ntools: [read_file, run_command]\n" in gen.agy_expert_md(reg, ro_expert)


def test_expertgate_accepts_agy_agent_card_receipt(repo):
    # Red if: after an expert reads .agents/agents/<id>.md, the expert required-reading gate still treats the index pack as unread
    gen.generate(repo)
    assert EG.unread(repo, "s-agy", "gideon-ha")
    RL.Receipts(repo, "s-agy").mark(".agents/agents/gideon-ha.md")
    assert EG.unread(repo, "s-agy", "gideon-ha") == []


def test_hooks_main_ledger_counts_agy_deny(repo, monkeypatch, capsys):
    # Red if: hooks._ledger ignores agy-pre JSON deny output, so repeated blocks are not recorded and escalated
    monkeypatch.setattr(AH, "inspect_agy_process", lambda **_k: AH.AgyProc(agent="", headless=False, found=True))
    payload = json.dumps({
        "conversationId": "conv-ledger",
        "cwd": str(repo),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "gideon" / "cli.py")}},
    })
    for i in range(3):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        rc = hooks.main("agy-pre")
        assert rc == 0
        res = json.loads(capsys.readouterr().out)
        assert res["decision"] == "deny"
        if i == 2:
            assert "3 times" in res["reason"] or "Stop" in res["reason"]


def test_agy_type_broken_registry_dispatch_dev_session_gate_file_denied(repo, monkeypatch, capsys):
    # Red if (same logic for all four): with a registry that is valid TOML but has wrong field types (capability runs_on = 3), an agy domain dev session's
    #          run_command makes `C.load` raise TypeError in the domain coordination / expert required-reading gate, bubbling to the hook entry and failing open, so the later write gate
    #          (domain dev gate) is skipped — `bin/gideon run …` / plain cp followed by writing .claude/settings.json is allowed
    p = repo / "config" / "capabilities.toml"
    p.write_text(p.read_text(encoding="utf-8") + '\n[[capability]]\nid = "ha.zz"\nexpert = "gideon-ha"\ntitle = "t"\n'
                 'kind = "read"\nstatus = "proposed"\nruns_on = 3\n', encoding="utf-8")
    monkeypatch.setattr(AH, "inspect_agy_process", lambda **_k: AH.AgyProc(agent="gideon-ha", headless=True, found=True))
    monkeypatch.setenv(DM.DEV_ENV, "conv-ha")
    for cmd in ("bin/gideon run ha.entity_state entity_id=x; cp /tmp/x .claude/settings.json",
                "cp /tmp/x .claude/settings.json"):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "conversationId": "conv-ha", "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(repo)}}})))
        assert hooks.main("agy-pre") == 0
        res = json.loads(capsys.readouterr().out)
        assert res["decision"] == "deny", (cmd, res)
        assert "registry unreadable" in res["reason"] or "domain dev gate" in res["reason"], res   # hooks.py registry-broken / devmode domain dev gate


def test_manage_subagents_classification_and_fail_closed(repo):
    # Red if: manage_subagents(Action=list) wrongly blocked fail-closed / unknown Action or kill without args silently allowed /
    # list vs kill/kill_all not separated into read-only vs side effect
    assert AH.is_known_tool("manage_subagents")
    assert "manage_subagents" not in AH.PASS_TOOLS
    assert AH.classify_manage_subagents({"Action": "list"}) == ("read", "")
    assert AH.classify_manage_subagents({"Action": '"list"'}) == ("read", "")
    assert AH.classify_manage_subagents({"Action": "kill", "ConversationIds": ["sub-1"]}) == ("side_effect", "")
    assert AH.classify_manage_subagents({"Action": "kill", "ConversationIds": "sub-1"}) == ("side_effect", "")
    assert AH.classify_manage_subagents({"Action": "kill_all"}) == ("side_effect", "")
    for bad in ({}, {"Action": ""}, {"Action": "exec"}, {"Action": "send_input"}, {"Action": "kill"},
                {"Action": "kill", "ConversationIds": []}, {"Action": "kill", "ConversationIds": [""]},
                {"Action": "kill", "ConversationIds": "  "}):
        kind, why = AH.classify_manage_subagents(bad)
        assert kind == "unknown" and why, bad

    bare = AH.AgyProc(agent="", headless=False, found=True)

    def pre(args):
        return AH.handle_pre({"conversationId": "conv-ms", "cwd": str(repo),
                              "toolCall": {"name": "manage_subagents", "args": args}}, proc=bare, env={})

    assert pre({"Action": "list"}) == {"decision": "allow"}
    assert pre({"Action": "kill", "ConversationIds": ["sub-1"]}) == {"decision": "allow"}
    assert pre({"Action": "kill_all"}) == {"decision": "allow"}
    for bad in ({}, {"Action": "exec"}, {"Action": "kill"}, {"Action": "kill", "ConversationIds": []}):
        r = pre(bad)
        assert r["decision"] == "deny" and "fail-closed" in r["reason"], (bad, r)
