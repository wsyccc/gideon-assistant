# -*- coding: utf-8 -*-
"""Gate deny ledger: every block is recorded; same session + same gate: stop notice on the 3rd, automatic gap item on the 5th."""
from __future__ import annotations

import io
import json

import pytest

from gideon.dev import bggate as BG
from gideon.dev import denyledger as DL
from gideon.dev import egogate as EG
from gideon.dev import hooks
from gideon.dev import shellgate as SG


class FakeFiler:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, list[str], str]] = []
        self.fail = fail

    def __call__(self, title, acceptance, notes):
        self.calls.append((title, acceptance, notes))
        if self.fail:
            raise RuntimeError("db unreachable")
        return f"bl-fake{len(self.calls)}"


# ---- identification: use each gate's real message to lock "every gate is recognized" ----

def _real_messages() -> list[tuple[str, str]]:
    return [
        (hooks.coord_message(["src/gideon/x.py"]), "coord"),
        (hooks.bash_violation("bin/gideon run calendar.create_event title=x", None,
                              {"session_id": "s", "tool_input": {"command": "x"}}), "domain-coord"),
        (hooks.bash_violation("bin/gideon run notify.owner_push title=x", None,
                              {"session_id": "deny-eg-1", "agent_type": "gideon-ha",
                               "tool_input": {"command": "x"}}), "expert-reading"),
        (hooks.gate_message("s", [("AGENTS.md", "required")]), "rules-write"),
        ("⛔ rules file or feature card is malformed, fix it first: x", "rules-broken"),
        (SG.violation("pkill -f pytest"), "shell-gate"),
        (hooks.bash_violation("git stash"), "shell-gate"),       # stash now hits the dead-command gate (STASH_WHY) or the shell discipline gate first
        (hooks.STASH_WHY, "stash"),
        (hooks.bash_violation("git commit --no-verify -m x"), "dead-command"),
        (hooks.bash_violation("git commit -n -m x"), "dead-command"),
        (hooks.bash_violation("git push -f origin main"), "dead-command"),
        (BG.agent_deny_message({"description": "x"}), "bg-agent"),
        (BG.stop_message([]), "bg-stop"),
        (EG.block_message([{"id": 7, "name": "x", "ownership": "agent", "createdBy": "agent"}]), "ego-stop"),
        ("config validation failed, generated files not updated:\nx", "config-check"),
    ]


def test_every_real_gate_message_is_classified():
    # Red when: a gate changes its message / a new gate is added and the ledger can't recognize it (falls to other, escalation counts the wrong gate)
    for msg, want in _real_messages():
        assert msg, want
        gid, _ = DL.classify(msg)
        if want == "shell-gate" and gid == "stash":        # git stash recognized via either path counts as success
            continue
        assert gid == want, (want, msg[:80])
    assert DL.classify("something random")[0] == DL.OTHER


# ---- counting and escalation ----

def test_first_two_denies_only_recorded(tmp_path):
    # Red when: the 1st / 2nd block already says stop (a gate doing its normal job gets called spinning)
    f = FakeFiler()
    for _ in range(2):
        assert DL.on_deny(tmp_path, "s1", "pre-bash", "shell discipline gate — x", "pkill -f x", filer=f) == ""
    recs = DL.entries(tmp_path, "s1")
    assert [r["gate"] for r in recs] == ["shell-gate", "shell-gate"] and recs[0]["target"] == "pkill -f x"
    assert recs[0]["session"] == "s1" and recs[0]["event"] == "pre-bash"
    assert f.calls == []


def test_third_deny_says_stop_fifth_files_backlog_once(tmp_path):
    # Red when: no stop on the 3rd; no item filed on the 5th; filed again on the 6th / 7th
    f = FakeFiler()
    outs = [DL.on_deny(tmp_path, "s1", "pre-write", "⛔ Gideon rules write gate: …", f"src/x{i}.py", filer=f)
            for i in range(1, 8)]
    assert outs[1] == "" and "Stop" in outs[2] and "3 times" in outs[2] and "backlog block" in outs[2]
    assert "Gap item filed automatically" not in outs[3]
    assert "Gap item filed automatically: bl-fake1" in outs[4] and "5 times" in outs[4]
    assert len(f.calls) == 1
    title, acc, notes = f.calls[0]
    assert "rules write gate" in title and "s1" in notes and "src/x5.py" in notes and acc
    assert "Gap item filed automatically" not in outs[5] and "Stop" in outs[6]
    assert len(f.calls) == 1


def test_counts_are_per_gate_and_per_session(tmp_path):
    # Red when: different gates / sessions are counted together (someone else's blocks stop you)
    f = FakeFiler()
    for _ in range(2):
        DL.on_deny(tmp_path, "s1", "pre-bash", "shell discipline gate — x", "a", filer=f)
        DL.on_deny(tmp_path, "s1", "pre-write", "⛔ Gideon rules write gate", "b", filer=f)
        DL.on_deny(tmp_path, "s2", "pre-bash", "shell discipline gate — x", "a", filer=f)
    assert DL.on_deny(tmp_path, "s2", "pre-write", "⛔ Gideon rules write gate", "b", filer=f) == ""
    assert "3 times" in DL.on_deny(tmp_path, "s1", "pre-bash", "shell discipline gate — x", "a", filer=f)


def test_unknown_session_recorded_but_never_escalates(tmp_path):
    # Red when: blocks without a session id all go into one bucket, stopping unrelated sessions / filing junk items
    f = FakeFiler()
    for _ in range(6):
        assert DL.on_deny(tmp_path, "", "codex-pre", "shell discipline gate", "x", filer=f) == ""
    assert len(DL.entries(tmp_path, "")) == 6 and f.calls == []
    assert DL.on_deny(tmp_path, "../etc", "pre-bash", "shell discipline gate", "x", filer=f) == ""


def test_filer_failure_keeps_deny_and_retries_next_time(tmp_path):
    # Red when: a filing failure propagates (hook crashes -> fail-open pass) or is never retried
    bad = FakeFiler(fail=True)
    outs = [DL.on_deny(tmp_path, "s1", "pre-bash", "shell discipline gate", "x", filer=bad) for _ in range(5)]
    assert "Auto-filing the gap item failed" in outs[4] and "RuntimeError" in outs[4]
    good = FakeFiler()
    assert "Gap item filed automatically: bl-fake1" in DL.on_deny(tmp_path, "s1", "pre-bash", "shell discipline gate", "x", filer=good)


def test_corrupt_ledger_line_skipped(tmp_path):
    # Red when: one half-written ledger line (concurrent write) crashes the hook
    f = DL._ledger_file(tmp_path, "s1")
    f.parent.mkdir(parents=True)
    f.write_text('{"type": "deny", "gate": "coord"}\n{"type": "de\n', encoding="utf-8")
    DL.on_deny(tmp_path, "s1", "pre-write", "Gideon main session only coordinates", "src/a.py", filer=FakeFiler())
    assert "3 times" in DL.on_deny(tmp_path, "s1", "pre-write", "Gideon main session only coordinates", "x", filer=FakeFiler())
    assert sum(1 for r in DL.entries(tmp_path, "s1") if r.get("gate") == "coord") == 3


def test_default_filer_adds_real_backlog_item_in_file_mode(tmp_path):
    # Red when: the default filer calls the backlog API wrong (the 5th block can't file from a real hook)
    fid = DL.default_filer(tmp_path)("Gate gap: test", ["a"], "n")
    from gideon.dev import backlog as B
    it = B.Backlog(tmp_path).get(fid.split("(")[0])
    assert it.kind == "bug" and it.expert == "gideon-dev" and not it.auto and it.acceptance == ["a"]


def test_target_of_shapes():
    # Red when: the target is extracted wrong (the ledger can't show what was blocked)
    assert DL.target_of({"tool_input": {"command": "a\n  b"}}) == "a b"
    assert DL.target_of({"tool_input": {"command": ["bash", "-lc", "x"]}}) == "bash -lc x"
    assert DL.target_of({"tool_input": {"file_path": "/r/src/a.py"}}, lambda p: "src/a.py") == "src/a.py"
    assert DL.target_of({"tool_input": {"description": "d"}}).startswith("agent: d")
    assert DL.target_of({"hook_event_name": "Stop"}) == "(end of turn)"
    assert len(DL.target_of({"tool_input": {"command": "x" * 500}})) <= 161


def test_long_command_keeps_full_copy_for_replay(root, monkeypatch, capsys):
    # Red if: the ledger keeps only the 160-char cut command (replay can't judge), or a short command also gets a full copy; full doesn't keep newlines
    tmp, _ = root
    long_cmd = "echo " + "x" * 300 + "\npkill -f pytest"
    for cmd in (long_cmd, "pkill -f pytest"):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"session_id": "f1", "tool_name": "Bash", "tool_input": {"command": cmd}})))
        assert hooks.main("pre-bash") == 2
    capsys.readouterr()
    long_rec, short_rec = DL.entries(tmp, "f1")
    assert long_rec["target"].endswith("…") and long_rec["full"] == long_cmd
    assert "full" not in short_rec
    assert len(DL.target_of({"tool_input": {"command": "y" * 5000}}, limit=DL.FULL_MAX)) == DL.FULL_MAX + 1


def test_ledger_redacts_secrets_keeps_line_breaks_and_cwd(root, monkeypatch, capsys):
    # Red if (dev-review round 1): the ledger (synced to the NAS) records tokens / passwords of commands as is; U+2028 etc. split a json line so it can't be read back;
    # cwd not recorded (replay computes relative paths from the repo root)
    tmp, _ = root
    cmd = "curl -H 'Authorization: Bearer abcdefgh12345' --token=s3cr3tvalue x; echo \u2028" + "y" * 200 + "\npkill -f pytest"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "r1", "tool_name": "Bash", "cwd": "/tmp/wt", "tool_input": {"command": cmd}})))
    assert hooks.main("pre-bash") == 2
    capsys.readouterr()
    raw = DL._ledger_file(tmp, "r1").read_text(encoding="utf-8")
    assert "abcdefgh12345" not in raw and "s3cr3tvalue" not in raw and "\u2028" not in raw
    (rec,) = DL.entries(tmp, "r1")
    assert rec["cwd"] == "/tmp/wt" and "\u2028" in rec["full"] and rec["full"].endswith("pkill -f pytest")


def test_ledger_redacts_pem_and_url_password_marks_cut_and_kind(root, monkeypatch, capsys):
    # Red if (dev-review round 2): private keys in heredocs / DB URLs with passwords go into the ledger as is; cuts beyond FULL_MAX lack "…"
    # (replay would report as allowed what only the later half gets blocked); "is a command" not recorded (file names with spaces taken as commands); Codex workdir not recorded as cwd
    tmp, _ = root
    key = "PRIVATE" + " KEY-----"            # split: the whole string would count as a private key for test_no_secrets
    pem = f"-----BEGIN OPENSSH {key}\nAAAAsecretKEYbody\n-----END OPENSSH {key}"
    cmd = f"cat > /tmp/k <<'X'\n{pem}\nX\npsql postgres://u:hunter2pw@db/x\n" + "y" * 2100 + "\npkill -f pytest"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "r2", "tool_name": "Bash", "tool_input": {"command": cmd, "workdir": "/tmp/wd"}})))
    assert hooks.main("pre-bash") == 2
    capsys.readouterr()
    raw = DL._ledger_file(tmp, "r2").read_text(encoding="utf-8")
    assert "AAAAsecretKEYbody" not in raw and "hunter2pw" not in raw
    (rec,) = DL.entries(tmp, "r2")
    assert rec["full"].endswith("…") and rec["cmd"] is True and rec["cwd"] == "/tmp/wd"


def test_ledger_redacts_before_cutting(root, monkeypatch, capsys):
    # Red if (dev-review round 3): cut before redacting: the cut lands between the URL password and @ (target 160 chars / full 2000),
    # the plaintext password goes into the ledger; redacting a private key block across the cut swallows the "…" too and replay takes it as complete
    tmp, _ = root
    for n, pad in (("c1", 130), ("c2", 1965)):
        cmd = "y" * pad + " psql postgres://u:hunter2pw" + "z" * 30 + "@db/x\npkill -f pytest"
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"session_id": n, "tool_name": "Bash", "tool_input": {"command": cmd}})))
        assert hooks.main("pre-bash") == 2
        capsys.readouterr()
        assert "hunter2pw" not in DL._ledger_file(tmp, n).read_text(encoding="utf-8"), n
    key = "PRIVATE" + " KEY-----"            # split: the whole string would count as a private key for test_no_secrets
    pem = f"-----BEGIN RSA {key}\n" + "k" * 2500 + f"\n-----END RSA {key}"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "c3", "tool_name": "Bash", "tool_input": {"command": "pkill -f x; cat <<X\n" + pem + "\nX\n" + "q" * 2100}})))
    assert hooks.main("pre-bash") == 2
    capsys.readouterr()
    (rec,) = DL.entries(tmp, "c3")
    assert "kkkk" not in rec["full"] and rec["full"].endswith("…")


# ---- end to end via the real entry hooks.main (three CLIs) ----

@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)
    fake = FakeFiler()
    monkeypatch.setattr(DL, "default_filer", lambda r: fake)
    return tmp_path, fake


@pytest.mark.parametrize("event,payload", [
    ("pre-bash", {"session_id": "e1", "tool_name": "Bash", "tool_input": {"command": "pkill -f pytest"}}),
    ("codex-pre", {"session_id": "e1", "tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "pkill -f x"]}}),
    ("qwen-pre", {"session_id": "e1", "tool_name": "run_shell_command", "tool_input": {"command": "pkill -f x"}}),
])
def test_hook_main_records_and_escalates_all_three_clis(root, monkeypatch, capsys, event, payload):
    # Red when: hooks.main is not wired to the ledger (some CLI's blocks not recorded / no stop on 3rd / no item on 5th)
    tmp, fake = root
    errs = []
    for _ in range(5):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert hooks.main(event) == 2                      # still blocked
        errs.append(capsys.readouterr().err)
    assert "shell discipline gate" in errs[0] and "gate deny ledger" not in errs[1]
    assert "shell discipline gate" in errs[2] and "3 times" in errs[2]
    assert "Gap item filed automatically: bl-fake1" in errs[4] and len(fake.calls) == 1
    recs = DL.entries(tmp, "e1")
    assert len(recs) == 6 and recs[0]["event"] == event and "pkill" in recs[0]["target"]


def test_hook_main_allowed_calls_not_recorded(root, monkeypatch, capsys):
    # Red when: allowed calls are recorded too (normal work counted as blocks)
    tmp, _ = root
    for _ in range(4):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"session_id": "e2", "cwd": str(tmp), "tool_input": {"command": "git status"}})))
        assert hooks.main("pre-bash") == 0
    assert DL.entries(tmp, "e2") == []


def test_hook_main_stop_block_reason_gets_escalation(root, monkeypatch, capsys):
    # Red when: Stop blocks are not recorded, or the escalation text is missing from reason (agents don't see Stop's stderr)
    tmp, _ = root
    reason = BG.stop_message([])
    monkeypatch.setattr(hooks, "bg_stop", lambda d: (json.dumps({"decision": "block", "reason": reason},
                                                                ensure_ascii=False), ""))
    outs = []
    for _ in range(3):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "e3", "hook_event_name": "Stop"})))
        assert hooks.main("stop") == 0
        outs.append(json.loads(capsys.readouterr().out))
    assert outs[0]["reason"] == reason
    assert outs[2]["decision"] == "block" and "3 times" in outs[2]["reason"] and "background work gate" in outs[2]["reason"]
    assert [r["gate"] for r in DL.entries(tmp, "e3")] == ["bg-stop"] * 3


def test_hook_main_ledger_crash_does_not_change_verdict(root, monkeypatch, capsys):
    # Red when: a ledger crash turns a block into a pass (or vice versa)
    monkeypatch.setattr(DL, "on_deny", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "e4", "tool_input": {"command": "pkill -f x"}})))
    assert hooks.main("pre-bash") == 2
    assert "shell discipline gate" in capsys.readouterr().err
