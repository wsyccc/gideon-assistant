# -*- coding: utf-8 -*-
"""ego TaskSpace wrap-up gate: at Stop, spaces opened / claimed in **this session's** transcript that still belong to
the agent are blocked; spaces of other sessions / the sibling harness are not; viewing someone else's space is not a
claim; user-owned spaces are untouched; not installed / unreadable -> pass.

Turns red if: it blocks on "every agent space on this machine" again (replay of #123 / #136), viewing by id counts as a
claim, subagent transcripts are not read, named-instance claims leak into the default instance, ids reused without a
name check, unreadable becomes block, or interactive sessions / stop_hook_active get exempted.
"""
from __future__ import annotations

import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gideon.dev import denyledger as DL
from gideon.dev import egogate as EG
from gideon.dev import hooks

USER = {"id": 0, "name": "", "ownership": "user", "createdBy": "user"}
LARK = {"id": 7, "name": "Lark setup", "ownership": "agent", "createdBy": "agent"}
# Real incident: two spaces opened by another agent on the work side; the Gideon main session never touched them
KYC = {"id": 123, "name": "work KYC share test", "ownership": "agent", "createdBy": "agent"}
PASSKEY = {"id": 136, "name": "work passkey batch", "ownership": "agent", "createdBy": "agent"}


# ---- transcript fixtures: Claude Code 2.1.x JSONL shape (assistant tool_use on one line, user tool_result on another) ----

def _use(tid: str, cmd: str, at: str) -> str:
    return json.dumps({"type": "assistant", "timestamp": at, "sessionId": "s1", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd, "description": "x"}}]}}, ensure_ascii=False)


def _result(tid: str, out, at: str, err: bool = False) -> str:
    return json.dumps({"type": "user", "timestamp": at, "sessionId": "s1", "message": {"role": "user", "content": [
        {"tool_use_id": tid, "type": "tool_result", "content": out, "is_error": err}]},
        "toolUseResult": {"stdout": "", "stderr": out if isinstance(out, str) else ""}}, ensure_ascii=False)


def _calls(*pairs) -> list[str]:
    """pairs = (command, output[, is_error]); timestamps assigned in order (10:01, 10:02 …)."""
    lines = [json.dumps({"type": "user", "timestamp": "2026-11-23T10:00:00Z", "message": {"role": "user", "content": "start"}})]
    for k, (cmd, out, *err) in enumerate(pairs):
        lines += [_use(f"toolu_{k}", cmd, f"2026-11-23T10:{k + 1:02d}:00Z"),
                  _result(f"toolu_{k}", out, f"2026-11-23T10:{k + 1:02d}:30Z", bool(err and err[0]))]
    return lines


def _transcript(tmp_path: Path, lines: list[str], sub: list[str] | None = None) -> str:
    p = tmp_path / "proj" / "s1.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if sub is not None:
        d = p.parent / "s1" / "subagents"
        d.mkdir(parents=True)
        (d / "agent-a1.jsonl").write_text("\n".join(sub) + "\n", encoding="utf-8")
    return str(p)


def _decide(tmp_path, lines, spaces, sub=None):
    payload = {"session_id": "s1", "transcript_path": _transcript(tmp_path, lines, sub)}
    return EG.decide_stop(payload, lambda: spaces)


OPEN_LARK = ("ego-browser nodejs <<'EOF'\nconst task = await taskSpace(\"Lark setup\");\n"
             "console.log({ taskSpaceId: task.spaceId, page: task.page(\"p1\").label });\nEOF",
             "{ taskSpaceId: 7, page: 'p1' }")
PEEK_KYC = ("ego-browser nodejs -e 'const t = await taskSpace(123); console.log({ spaceId: t.spaceId, tabs: await t.tabs() })'",
            "{ spaceId: 123, tabs: [] }")


# ---- replay: another agent's spaces are open, this session never opened any -> pass ----

def test_replay_1123_other_agents_spaces_do_not_block(tmp_path):
    # Red when: it blocks on "every ownership=agent on this machine" again (the old rule blamed #123 / #136 on this session and blocked 20 times)
    lines = _calls(("bin/gideon-dev backlog list", "…"), ("ego-browser nodejs -e 'console.log(JSON.stringify(await listTaskSpaces()))'",
                                                          json.dumps([USER, KYC, PASSKEY])))
    assert not _decide(tmp_path, lines, [USER, KYC, PASSKEY]).block


def test_no_ego_claims_does_not_even_list(tmp_path):
    # Red when: it connects to ego without any claim (each Stop waits up to 20s for nothing)
    def boom():
        raise AssertionError("should not list spaces")
    payload = {"transcript_path": _transcript(tmp_path, _calls(("ls", "x")))}
    assert not EG.decide_stop(payload, boom).block


def test_own_unfinished_space_blocks_and_names_only_it(tmp_path):
    # Red when: this session's own unfinished space passes; or someone else's #123 / #136 gets named too
    d = _decide(tmp_path, _calls(OPEN_LARK), [USER, LARK, KYC, PASSKEY])
    assert d.block and "id=7" in d.message and "taskSpace(7)" in d.message and "keep: []" in d.message
    assert "123" not in d.message and "136" not in d.message and "id=0" not in d.message
    assert d.message.startswith("⛔ " + EG.GATE_TAG)


def test_own_space_finished_or_handed_back_passes(tmp_path):
    # Red when: still blocks after wrap-up (space gone / handed back to user / handOff to a person)
    lines = _calls(OPEN_LARK)
    assert not _decide(tmp_path, lines, [USER, KYC]).block
    assert not _decide(tmp_path, lines, [USER, dict(LARK, ownership="user")]).block
    assert not _decide(tmp_path, lines, [USER, dict(LARK, ownership="agentDelegatedToUser")]).block


@pytest.mark.parametrize("peek", [
    PEEK_KYC,
    ("ego-browser nodejs -e 'const ID = 123; const t = await taskSpace(ID); console.log({ taskSpaceId: t.spaceId })'",
     "{ taskSpaceId: 123 }"),
])
def test_peeking_other_space_by_id_is_not_a_claim(tmp_path, peek):
    # Red when: touching someone else's space by id just to look (incl. a const-bound id) counts as a claim, forcing this session to close it
    assert not _decide(tmp_path, _calls(peek), [USER, KYC, PASSKEY]).block
    # Same script opens its own space and peeks at #123: only its own counts
    both = ("ego-browser nodejs -e 'const t = await taskSpace(\"Lark setup\"); const o = await taskSpace(123); "
            "console.log({ taskSpaceId: t.spaceId }, { spaceId: o.spaceId })'", "{ taskSpaceId: 7 } { spaceId: 123 }")
    d = _decide(tmp_path, _calls(both), [USER, LARK, KYC])
    assert d.block and "id=7" in d.message and "123" not in d.message


def test_resume_own_space_by_id_still_counts(tmp_path):
    # Red when: the skill docs' "resume" flow (first round prints taskSpaceId, later taskSpace(7)) is not attributed to this session and passes unfinished
    resume = ("ego-browser nodejs -e 'const t = await taskSpace(7); await t.page(\"p1\").goto(\"https://x\")'", "")
    lines = _calls(("ego-browser nodejs -e 'const t = await taskSpace(goal); console.log({ taskSpaceId: t.spaceId })'",
                    "{ taskSpaceId: 7 }"), resume)
    assert _decide(tmp_path, lines, [USER, dict(LARK, name="whatever")]).block


def test_skill_template_with_const_space_id(tmp_path):
    # Red when: the skill docs' opening template (const SPACE_ID = null; four calls in a ternary) does not recognize the newly opened space
    tpl = ("ego-browser nodejs <<'EOF'\nconst SPACE_ID = null;\nconst entry = SPACE_ID === null ? undefined : "
           "(await listTaskSpaces()).find((s) => s.id === SPACE_ID);\nconst task = !entry ? await taskSpace(\"check Lark config\")"
           " : entry.ownership === \"user\" ? await claimTaskSpace(SPACE_ID) : entry.ownership === \"agentDelegatedToUser\""
           " ? await takeOverTaskSpace(SPACE_ID) : await taskSpace(SPACE_ID);\nconsole.log({ taskSpaceId: task.spaceId });\nEOF")
    d = _decide(tmp_path, _calls((tpl, "{ taskSpaceId: 41 }")),
                [USER, KYC, {"id": 41, "name": "check Lark config", "ownership": "agent", "createdBy": "agent"}])
    assert d.block and "id=41" in d.message and "123" not in d.message


def test_claimed_user_space_finish_keeps_all(tmp_path):
    # Red when: a claimed user space also gets keep: [] (which would close the owner's own tabs)
    space = {"id": 5, "name": "", "ownership": "agent", "createdBy": "user"}
    d = _decide(tmp_path, _calls(("ego-browser nodejs -e 'const t = await claimTaskSpace(5)'", "")), [USER, space])
    assert d.block and "taskSpace(5)" in d.message and 'keep: "all"' in d.message


def test_named_instance_claims_not_counted(tmp_path):
    # Red when: claims on a named instance (ids counted separately) are attributed to the default instance, blocking the wrong space
    cmd = "ego-browser --ego-server-name=ego-klasso nodejs -e 'const t = await claimTaskSpace(123)'"
    assert not _decide(tmp_path, _calls((cmd, "{ spaceId: 123 }")), [USER, KYC]).block


@pytest.mark.parametrize("cmd", [
    # Shape actually run in a session: ssh to another host, two ego-browser calls inside quotes
    "timeout 120 ssh -o BatchMode=yes friday 'ego-browser nodejs -e \"const t = await taskSpace(\\\"x\\\")\" 2>&1 | tail -2; "
    "ego-browser nodejs -e \"const t = await claimTaskSpace(123)\"'",
    # Shape actually run: ego-browser with a path
    "ssh friday '~/.local/bin/ego-browser nodejs -e \"const t = await taskSpace(\\\"Lark setup\\\")\"'",
])
def test_remote_ego_over_ssh_not_counted(tmp_path, cmd):
    # Red when: ego claims run over ssh on another machine are attributed locally (colliding ids / names block the wrong space)
    assert not _decide(tmp_path, _calls((cmd, "{ taskSpaceId: 7 }")), [USER, LARK, KYC]).block


def test_text_mentioning_ego_is_not_an_opaque_claim(tmp_path):
    # Red when: a half `taskSpace("` inside a grep-like command counts as an "unresolvable claim" and printed taskSpaceIds get attributed to this session
    cmd = 'grep -n "taskSpace(\\"" docs/a.md && grep -c ego-browser nodejs.md'
    assert not _decide(tmp_path, _calls((cmd, "docs/x.md:3: console.log({ taskSpaceId: 7 })")), [USER, LARK]).block


def test_skill_template_resuming_someone_elses_space_is_a_peek(tmp_path):
    # Red when: the template's SPACE_ID holds someone else's agent space, only the taskSpace(SPACE_ID) branch ran,
    # yet the untaken claimTaskSpace(SPACE_ID) counts as a claim, forcing this session to close someone else's space
    tpl = ("ego-browser nodejs <<'EOF'\nconst SPACE_ID = 123;\nconst entry = (await listTaskSpaces()).find((s) => s.id === SPACE_ID);\n"
           "const task = !entry ? await taskSpace(\"check Lark config\") : entry.ownership === \"user\" ? await claimTaskSpace(SPACE_ID)"
           " : entry.ownership === \"agentDelegatedToUser\" ? await takeOverTaskSpace(SPACE_ID) : await taskSpace(SPACE_ID);\n"
           "console.log({ taskSpaceId: task.spaceId });\nEOF")
    assert not _decide(tmp_path, _calls((tpl, "{ taskSpaceId: 123 }")), [USER, KYC]).block


FINISH_7 = ("ego-browser nodejs -e 'const t = await taskSpace(7); await t.finish({ keep: [] });'", "")


def test_finished_space_released_then_reused_by_others_passes(tmp_path):
    # Red when: claims only grow — after this session finishes, another session reopens the same name (new id) / reclaims the same id and this session's Stop still blocks
    other_same_name = dict(LARK, id=9)
    assert not _decide(tmp_path, _calls(OPEN_LARK, FINISH_7), [USER, other_same_name]).block
    assert not _decide(tmp_path, _calls(OPEN_LARK, FINISH_7), [USER, LARK]).block
    # Receipts count too: the script touched two spaces and printed the receipt for 7
    two = ("ego-browser nodejs -e 'const a = await taskSpace(7); const b = await taskSpace(\"x\"); "
           "console.log(JSON.stringify(await a.finish({ keep: [] })))'",
           '{"spaceId":7,"closedSpace":true,"keptManagedLabels":[],"closedManagedLabels":["p1"],"preservedUnmanagedCount":0}')
    assert not _decide(tmp_path, _calls(OPEN_LARK, two), [USER, other_same_name]).block


def test_failed_finish_does_not_release(tmp_path):
    # Red when: a failed finish command (not actually finished) counts as wrapped up and an agent-owned space passes
    assert _decide(tmp_path, _calls(OPEN_LARK, FINISH_7 + (True,)), [USER, LARK]).block


def test_reopen_after_finish_counts_again(tmp_path):
    # Red when: after wrap-up this session opens a same-named space again, which gets swallowed by the earlier release
    assert _decide(tmp_path, _calls(OPEN_LARK, FINISH_7, (OPEN_LARK[0], "{ taskSpaceId: 8 }")), [USER, dict(LARK, id=8)]).block


def test_mixed_instance_output_ids_not_attributed(tmp_path):
    # Red when: one command hits both the default and a named instance, and ids printed by the named instance in the combined output are attributed to the default instance
    cmd = ("ego-browser nodejs -e 'const t = await taskSpace(n); console.log({ taskSpaceId: t.spaceId })'; "
           "ego-browser --ego-server-name=ego-klasso nodejs -e 'const u = await taskSpace(m); console.log({ taskSpaceId: u.spaceId })'")
    assert not _decide(tmp_path, _calls((cmd, "{ taskSpaceId: 41 }\n{ taskSpaceId: 123 }")), [USER, KYC]).block


def test_dynamic_template_string_name_counts(tmp_path):
    # Red when: taskSpace(`goal ${x}`) is missed entirely and the printed id passes unfinished
    cmd = "ego-browser nodejs -e 'const x = 1; const t = await taskSpace(`goal ${x}`); console.log({ taskSpaceId: t.spaceId })'"
    assert _decide(tmp_path, _calls((cmd, "{ taskSpaceId: 9 }")),
                   [USER, {"id": 9, "name": "goal 1", "ownership": "agent", "createdBy": "agent"}]).block


def test_hook_blocked_call_never_ran_not_counted(tmp_path):
    # Red when: claimTaskSpace(123) blocked by a hook / permission (never ran) counts as a claim; a real run with non-zero exit still counts
    blocked = ("ego-browser nodejs -e 'const t = await claimTaskSpace(123)'",
               'PreToolUse:Bash hook error: ["$CLAUDE_PROJECT_DIR"/bin/gideon-dev hook pre-bash]: ⛔ …', True)
    assert not _decide(tmp_path, _calls(blocked), [USER, KYC]).block
    ran = (OPEN_LARK[0] + "; false", "Exit code 1\n{ taskSpaceId: 7, page: 'p1' }", True)
    assert _decide(tmp_path, _calls(ran), [USER, LARK]).block


@pytest.mark.parametrize("peek", [
    "ego-browser nodejs -e 'const e = (await listTaskSpaces()).find((s) => s.name.includes(\"KYC\")); "
    "const t = await taskSpace(e.id); console.log({ taskSpaceId: t.spaceId })'",
    "ego-browser nodejs -e 'const t = await taskSpace(SPACE_ID); console.log({ taskSpaceId: t.spaceId })'",
])
def test_peek_by_id_expression_not_a_claim(tmp_path, peek):
    # Red when: taskSpace(e.id) / taskSpace(SPACE_ID) used just to look at someone else's space is treated as "opening a new one with an unresolvable argument" and the printed id is attributed to this session
    assert not _decide(tmp_path, _calls((peek, "{ taskSpaceId: 123 }")), [USER, KYC]).block


def test_name_pinned_to_its_id(tmp_path):
    # Red when: this session's #7 "Lark setup" is closed externally, another session opens #9 with the same name, and matching by name alone blocks wrongly
    assert not _decide(tmp_path, _calls(OPEN_LARK), [USER, dict(LARK, id=9)]).block


def test_mixed_instance_script_and_receipt_ignored(tmp_path, monkeypatch):
    # Red when: script files referenced in the named-instance slice are attributed to the default instance; a finish receipt printed by the named instance erases a same-id default-instance claim
    js = tmp_path / "named.mjs"
    js.write_text('const t = await taskSpace("work KYC share test");\n', encoding="utf-8")
    os.utime(js, (T_BEFORE, T_BEFORE))
    cmd = f"ego-browser nodejs -e 'console.log(1)'; ego-browser --ego-server-name=x nodejs < {js}"
    assert not _decide(tmp_path, _calls((cmd, "")), [USER, KYC]).block
    rcpt = ("ego-browser nodejs -e 'console.log(1)'; ego-browser --ego-server-name=x nodejs -e "
            "'const t = await taskSpace(7); console.log(JSON.stringify(await t.finish({ keep: [] })))'",
            '{"spaceId":7,"closedSpace":true}')
    assert _decide(tmp_path, _calls(OPEN_LARK, rcpt), [USER, LARK]).block


@pytest.mark.parametrize("cmd", [
    "cat > docs/x.md <<'EOF'\nusage:\n  ego-browser nodejs -e 'const t = await taskSpace(\"Lark setup\")'\nEOF",
    "git commit -m \"$(cat <<'EOF'\nfix ego gate\n\nego-browser nodejs -e 'const t = await claimTaskSpace(7)'\nEOF\n)\"",
    "bin/gideon-python - <<-EOF\n\tx = 1\n\tego-browser nodejs -e 'const t = await taskSpace(\"Lark setup\")'\n\tEOF",
])
def test_heredoc_text_of_other_commands_not_execution(tmp_path, cmd):
    # Red when: an `ego-browser nodejs` example shown in another command's heredoc counts as execution, forcing this session to close someone else's same-named / same-id space
    assert not _decide(tmp_path, _calls((cmd, "")), [USER, LARK]).block


def test_reclaim_own_finished_space_with_template_counts(tmp_path):
    # Red when: after wrap-up with a kept page (keep p1), resuming next round via the skill template's claimTaskSpace(7) is treated as an "untaken branch" and passes
    keep = ("ego-browser nodejs -e 'const t = await taskSpace(7); await t.finish({ keep: [\"p1\"] });'", "")
    tpl = ("ego-browser nodejs <<'EOF'\nconst SPACE_ID = 7;\nconst entry = (await listTaskSpaces()).find((s) => s.id === SPACE_ID);\n"
           "const task = !entry ? await taskSpace(\"another goal\") : entry.ownership === \"user\" ? await claimTaskSpace(SPACE_ID)"
           " : await taskSpace(SPACE_ID);\nconsole.log({ taskSpaceId: task.spaceId });\nEOF", "{ taskSpaceId: 7 }")
    assert _decide(tmp_path, _calls(OPEN_LARK, keep, tpl), [USER, LARK]).block


def test_interrupted_finish_does_not_release(tmp_path):
    # Red when: an interrupted finish with no result counts as wrapped up
    lines = _calls(OPEN_LARK) + [_use("toolu_f", FINISH_7[0], "2026-11-23T11:00:00Z")]
    assert _decide(tmp_path, lines, [USER, LARK]).block


def test_order_by_completion_across_subagent(tmp_path):
    # Red when: ordering by start time: the main session starts at 10:01 and "Lark setup" opens at 10:03, but a subagent's 10:02 finish erases it
    sub = [_use("s1", OPEN_LARK[0], "2026-11-23T10:00:00Z"), _result("s1", OPEN_LARK[1], "2026-11-23T10:00:30Z"),
           _use("s2", FINISH_7[0], "2026-11-23T10:02:00Z"), _result("s2", "", "2026-11-23T10:02:30Z")]
    main = [_use("m1", OPEN_LARK[0], "2026-11-23T10:01:00Z"), _result("m1", "{ taskSpaceId: 8 }", "2026-11-23T10:03:00Z")]
    assert _decide(tmp_path, main, [USER, dict(LARK, id=8)], sub=sub).block


def test_escaped_double_quotes_in_dash_e(tmp_path):
    # Red when: shell escapes inside `-e "…taskSpace(\"name\")…"` double quotes are not recognized and this session's space passes unfinished
    cmd = 'ego-browser nodejs -e "const t = await taskSpace(\\"Lark setup\\"); console.log(1)"'
    assert _decide(tmp_path, _calls((cmd, "1")), [USER, LARK]).block


def test_subagent_transcript_claims_count(tmp_path):
    # Red when: only the main transcript is read and a subagent's space passes unfinished
    assert _decide(tmp_path, _calls(("ls", "")), [USER, LARK], sub=_calls(OPEN_LARK)).block


T_BEFORE = datetime(2026, 11, 23, 9, 59, tzinfo=timezone.utc).timestamp()     # fixture command runs at 10:01, result at 10:01:30
T_AFTER = datetime(2026, 11, 23, 10, 30, tzinfo=timezone.utc).timestamp()


def test_script_file_claims_count(tmp_path):
    # Red when: claims inside `ego-browser nodejs < /abs/x.mjs` are not read
    js = tmp_path / "open.mjs"
    js.write_text('const t = await taskSpace("Lark setup");\n', encoding="utf-8")
    os.utime(js, (T_BEFORE, T_BEFORE))
    assert _decide(tmp_path, _calls((f"ego-browser nodejs < {js}", "")), [USER, LARK]).block


def test_script_file_changed_after_run_or_not_regular_is_skipped(tmp_path):
    # Red when: Stop reads content rewritten after the run (calls that never ran count as claims); or reading a named pipe hangs Stop
    js = tmp_path / "open.mjs"
    js.write_text('const t = await taskSpace("Lark setup");\n', encoding="utf-8")
    os.utime(js, (T_AFTER, T_AFTER))
    assert not _decide(tmp_path, _calls((f"ego-browser nodejs < {js}", "")), [USER, LARK]).block
    fifo = tmp_path / "pipe.mjs"
    os.mkfifo(fifo)
    assert not _decide(tmp_path, _calls((f"ego-browser nodejs < {fifo}", "")), [USER, LARK]).block


def test_reused_id_with_other_name_not_attributed(tmp_path):
    # Red when: after an ego restart id 7 is reused for someone else's space and blocks on id alone (name "Lark setup" recorded at claim time does not match)
    assert not _decide(tmp_path, _calls(OPEN_LARK), [USER, dict(KYC, id=7)]).block


def test_interrupted_call_literal_still_counts(tmp_path):
    # Red when: an interrupted script with no result loses its literal claims
    lines = _calls(("ls", ""))[:1] + [_use("toolu_x", OPEN_LARK[0], "2026-11-23T11:00:00Z")]
    assert _decide(tmp_path, lines, [USER, LARK]).block


def test_unreadable_or_missing_transcript_passes(tmp_path):
    # Red when: unreadable session claims become a block (would lock people out)
    assert not EG.decide_stop({}, lambda: [USER, LARK]).block
    assert not EG.decide_stop({"transcript_path": str(tmp_path / "nope.jsonl")}, lambda: [USER, LARK]).block
    assert not _decide(tmp_path, _calls(OPEN_LARK), None).block


def test_no_cli_passes_without_reading_transcript(monkeypatch):
    # Red when: transcript is read even though ego-browser is not installed (server / rusty)
    monkeypatch.setattr(EG, "find_cli", lambda: None)
    def boom(_p):
        raise AssertionError("should not read transcript")
    assert not EG.decide_stop({"transcript_path": "/x"}, claims_of=boom).block
    assert EG.list_spaces() is None


def test_tool_result_content_as_blocks(tmp_path):
    # Red when: printed ids cannot be read when tool_result content is a list of blocks (spaces opened via variables go unrecognized)
    cmd = "ego-browser nodejs -e 'const t = await taskSpace(n); console.log({ taskSpaceId: t.spaceId })'"
    lines = _calls((cmd, [{"type": "text", "text": "{ taskSpaceId: 9 }"}]))
    assert _decide(tmp_path, lines, [USER, {"id": 9, "name": "x", "ownership": "agent", "createdBy": "agent"}]).block


def test_parse_skips_notice_lines():
    out = "[ego-browser:notice] update available\n" + json.dumps([USER, LARK]) + "\n"
    assert EG.parse_spaces(out) == [USER, LARK]
    assert EG.parse_spaces("garbage") is None


def test_list_spaces_reads_result_from_stderr(monkeypatch):
    # Red when: only stdout is parsed — real ego-browser without a TTY writes results to stderr, so agent spaces read as "unreadable" and pass
    import subprocess
    err = "[ego-browser:notice] update\n" + json.dumps([USER, LARK]) + "\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", err))
    assert EG.list_spaces("/x/ego-browser") == [USER, LARK]


# ---- hook entry ----

def _stop_via_hook(monkeypatch, capsys, tmp_path, lines, spaces):
    monkeypatch.setattr(EG, "find_cli", lambda: "/x/ego-browser")
    monkeypatch.setattr(EG, "list_spaces", lambda cli=None: spaces)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    payload = {"session_id": "s1", "hook_event_name": "Stop", "stop_hook_active": True,
               "transcript_path": _transcript(tmp_path, lines)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = hooks._main("stop")
    return rc, capsys.readouterr().out


def test_stop_hook_blocks_own_even_interactive_and_hook_active(monkeypatch, capsys, tmp_path):
    # Red when: hooks don't pass the payload to egogate (session unidentifiable), or interactive sessions / stop_hook_active get exempted
    rc, out = _stop_via_hook(monkeypatch, capsys, tmp_path, _calls(OPEN_LARK), [USER, LARK, KYC])
    assert rc == 0 and json.loads(out)["decision"] == "block"
    rc, out = _stop_via_hook(monkeypatch, capsys, tmp_path, _calls(PEEK_KYC), [USER, KYC, PASSKEY])
    assert rc == 0 and out == ""


def test_block_message_is_a_known_gate_in_deny_ledger():
    # Red when: the deny ledger records this gate as "unrecognized gate"; or a space name containing another gate's name gets attributed to that gate
    assert DL.classify(EG.block_message([LARK]))[0] == "ego-stop"
    assert DL.classify(EG.block_message([dict(LARK, name="test shell discipline gate / Gideon rules write gate")]))[0] == "ego-stop"
