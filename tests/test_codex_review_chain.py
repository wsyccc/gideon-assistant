# -*- coding: utf-8 -*-
"""Code review codex read-only profile will not start + review order fixed at codex → claude → agy.

Symptom: on friday, codex 0.174.0 with the read-only permission profile fails every time with `sandbox-exec: execvp() of ~/.local/bin/codex failed: Operation not permitted`
(the fs sandbox helper re-executes "its own path"; via a symlink, the read allow-list lacks the symlink dir), so each review silently fell to the next tier.
Locks: ① the read-only profile launches the real path (write profile unchanged); ② local sandbox fault: ⛔ report to pool / ⛔ switch account, alert once on repeated identical faults, success resets;
③ review order comes from `[dev_review]`, unaffected by the Claude-first window, no effect on other chains; ④ replay: account rate limited → next codex account, all three → Claude, Claude fails → agy;
⑤ the previous tier's failure reason goes into review output and record."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gideon.agents import codex as CX
from gideon.agents import codexfault as CF
from gideon.agents import enginepref as EP
from gideon.agents import runner as AR
from gideon.agents.base import Attempt
from gideon.dev import review as RV
from tests.poolcodexfake import FakeCodexPool
from tests.test_agents import CodexRun, TASK, codex_fail, codex_ok

TOK = "sk-ant-" + "oat01-" + "A" * 24                # assembled: no secret-shaped strings in the repo (test_no_secrets)
ROOT = Path(__file__).resolve().parents[1]
SANDBOX_ERR = ("Error: thread/start: thread/start failed: error creating thread: failed to load AGENTS.md instructions for "
               "environment `local`: fs sandbox helper failed with status exit status: 71: sandbox-exec: execvp() of "
               "'/Users/alex/.local/bin/codex' failed: Operation not permitted (code -32603)")


# ---------------- ① read-only profile launches the real path ----------------

def _linked_exe(tmp_path, monkeypatch):
    real = tmp_path / "releases" / "0.174.0" / "bin"
    real.mkdir(parents=True)
    (real / "codex").write_text("")
    link = tmp_path / "local-bin" / "codex"
    link.parent.mkdir()
    link.symlink_to(real / "codex")
    monkeypatch.setenv("GIDEON_CODEX_BIN", str(link))
    return link, real / "codex"


@pytest.mark.parametrize("tools,resolved", [("read", True), ("none", True), ("inspect", True), ("write", False)])
def test_read_only_profile_launches_the_real_path_not_the_symlink(tmp_path, monkeypatch, tools, resolved):
    # Red if: the read-only profile still launches codex via the symlink (seatbelt refuses the sandbox helper re-exec); the write profile changed along the way
    link, real = _linked_exe(tmp_path, monkeypatch)
    pool = FakeCodexPool(tmp_path)
    run = CodexRun({"acc-1": codex_ok(), "acc-2": codex_ok()})
    be = CX.CodexBackend(run, pick_fn=pool.pick, report_fn=pool.report, fault_fn=lambda s: {}, ok_fn=lambda: None)
    att, _ = be.run(AR.AgentTask(**TASK, tools=tools), cwd=tmp_path)
    assert att.status == "ok"
    assert run.calls[0]["argv"][0] == (str(real.resolve()) if resolved else str(link))


def test_read_profile_still_only_reads_the_install_dir_and_cwd_no_widening(tmp_path, monkeypatch):
    # Red if: the read allow-list is widened (home / symlink dir / whole disk) or network / write enabled just to make it start
    import tomllib
    link, real = _linked_exe(tmp_path, monkeypatch)
    work = Path(os.environ["GIDEON_STATE_DIR"]) / "ev"
    work.mkdir(parents=True)
    cfg = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="read"), work, CX.install_dir(CX.launch_path(str(link), AR.AgentTask(**TASK, tools="read")))))
    fs = cfg["permissions"][CX.READ_PROFILE]["filesystem"]
    allowed = {k for k, v in fs.items() if v == "read"}
    assert allowed == {":minimal", str(real.resolve().parent.parent), str(work.resolve())}
    assert cfg["permissions"][CX.READ_PROFILE]["network"]["enabled"] is False and "write" not in fs.values()


# ---------------- ② local sandbox fault: not the account's, alert once for repeated identical ones ----------------

def test_signature_recognizes_the_sandbox_failure_and_ignores_model_output():
    # Red if: this fault is not recognised (falls to classify → blamed on the account) / an ordinary failure (rate limit, model crash) is taken as a local fault
    s = CF.signature(SANDBOX_ERR)
    assert s and "sandbox helper failed" in s and "71" not in s and "N" in s
    assert CF.signature(SANDBOX_ERR.replace("71", "72")) == s                    # digits masked: same fault, same signature
    for ok_text in ("You've hit your usage limit", "model crashed", "", "unexpected status 401 Unauthorized"):
        assert CF.signature(ok_text) == ""


def _fault_be(tmp_path, monkeypatch, outcomes, alerts, **kw):
    link, _ = _linked_exe(tmp_path, monkeypatch)
    pool = FakeCodexPool(tmp_path)
    run = CodexRun(outcomes)
    st = tmp_path / "fault.json"
    be = CX.CodexBackend(run, pick_fn=pool.pick, report_fn=pool.report,
                         fault_fn=lambda sig: CF.note_fault(sig, notify=lambda t, b: alerts.append((t, b)) or True, host="friday", path=st),
                         ok_fn=lambda: CF.note_success(path=st))
    return be, run, pool, st


def test_local_sandbox_failure_is_not_the_accounts_fault_and_alerts_once(tmp_path, monkeypatch):
    # Red if: a local fault is reported to the pool to cool the account / retried on other accounts (all wasted) / silent downgrade (no alert) / alerts every time / reason missing from detail
    alerts = []
    be, run, pool, _ = _fault_be(tmp_path, monkeypatch, {"acc-1": SANDBOX_ERR, "acc-2": codex_ok()}, alerts)
    t = AR.AgentTask(**TASK, tools="read")
    a1 = be.run(t, cwd=tmp_path)
    assert a1.status == "unavailable" and "not the account" in a1.detail and "sandbox helper failed" in a1.detail
    assert [c["token"] for c in run.calls] == ["acc-1"] and pool.reports == [] and alerts == []        # 1st time: no account switch, no pool report, no alert yet
    be.run(t, cwd=tmp_path)
    assert len(alerts) == 1 and "friday" in alerts[0][0] and "sandbox helper failed" in alerts[0][1]       # 2nd in a row: alert once
    be.run(t, cwd=tmp_path)
    be.run(t, cwd=tmp_path)
    assert len(alerts) == 1 and pool.reports == []                                                      # same streak: no more alerts


def test_success_resets_the_streak_and_a_new_streak_alerts_again(tmp_path, monkeypatch):
    # Red if: success does not reset (the next streak never alerts) / a changed fault signature does not restart the count
    alerts, st = [], tmp_path / "s.json"
    def notify(t, b):
        alerts.append(t)
        return True
    CF.note_fault("A", notify=notify, host="h", path=st)
    CF.note_fault("A", notify=notify, host="h", path=st)
    assert len(alerts) == 1
    CF.note_success(path=st)
    CF.note_fault("A", notify=notify, host="h", path=st)
    assert len(alerts) == 1                                                                              # recounted after reset, 1st does not alert
    CF.note_fault("A", notify=notify, host="h", path=st)
    assert len(alerts) == 2
    CF.note_fault("B", notify=notify, host="h", path=st)
    assert CF.note_fault("B", notify=notify, host="h", path=st)["n"] == 2 and len(alerts) == 3           # changed signature counts from the start


def test_failed_alert_is_retried_next_time(tmp_path):
    # Red if: an alert that was not delivered (Feishu down) counts as sent and is never sent again
    st, tries = tmp_path / "s.json", []
    CF.note_fault("A", notify=lambda t, b: tries.append(1) or False, host="h", path=st)
    CF.note_fault("A", notify=lambda t, b: tries.append(1) or False, host="h", path=st)
    CF.note_fault("A", notify=lambda t, b: tries.append(1) or True, host="h", path=st)
    assert len(tries) == 2 and json.loads(st.read_text())["alerted"] is True


def test_ordinary_failure_still_goes_through_the_pool_classification(tmp_path, monkeypatch):
    # Red if: the local-fault criteria are too wide and swallow rate limit / auth failure as "local fault" (pool gets no limited, no account switch)
    alerts = []
    be, run, pool, _ = _fault_be(tmp_path, monkeypatch,
                                 {"acc-1": codex_fail("You've hit your usage limit. Try again later."), "acc-2": codex_ok()}, alerts)
    att, _ = be.run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    assert att.status == "ok" and [r["outcome"] for r in pool.reports] == ["limited", "ok"] and alerts == []


# ---------------- ③ order fixed at codex → claude → agy ----------------

def test_review_chain_is_configured_and_not_tied_to_the_claude_first_window(tmp_path, monkeypatch):
    # Red if: order hard-coded / repo config is not codex → claude → agy / after the 12-31 window it falls back to agy first / bad config raises
    assert EP.load_review(ROOT / "config" / "engine_prefs.toml") == ("codex", "claude", "agy")
    assert EP.review_chain() == ("codex", "claude", "agy")
    f = tmp_path / "p.toml"
    base = (ROOT / "config" / "engine_prefs.toml").read_text(encoding="utf-8")
    f.write_text(base.replace("2027-01-01T00:00:00-07:00", "2020-01-01T00:00:00-07:00"), encoding="utf-8")   # window long expired
    monkeypatch.setenv(EP.ENV, str(f))
    assert EP.review_chain() == ("codex", "claude", "agy") and AR.active_chain(EP.review_chain()) == ("codex", "claude", "agy")
    f.write_text(base.replace('chain = ["codex", "claude", "agy"]', 'chain = ["claude", "codex", "agy"]'), encoding="utf-8")
    assert EP.review_chain() == ("claude", "codex", "agy")                                               # order comes from config
    f.write_text(base.replace('chain = ["codex", "claude", "agy"]', 'chain = ["agy", "codex", "claude"]'), encoding="utf-8")
    with pytest.raises(EP.EnginePrefError):                                                              # agy before claude would vary with the window: rejected
        EP.load_review()
    assert EP.review_chain() == ("codex", "claude", "agy")
    f.write_text(base.replace('chain = ["codex", "claude", "agy"]', 'chain = ["codex", "gemini"]'), encoding="utf-8")
    assert EP.review_chain() == ("codex", "claude", "agy")                                               # bad config: built-in order, no raise
    f.write_text("not toml [[[", encoding="utf-8")
    assert EP.review_chain() == ("codex", "claude", "agy")


def test_other_chains_are_untouched():
    # Red if: fixing the code review order also changed other runner chains (high-tier copy review / deals analysis / main chain)
    assert AR.REVIEW_CHAIN == ("codex", "agy", "claude") and AR.CHAIN == ("qwen", "codex", "agy", "claude")


# ---------------- ④ replay: three codex accounts → claude → agy ----------------

class _B:
    def __init__(self, name, *outs):
        self.name, self.outs, self.calls = name, list(outs), 0

    def run(self, task, **kw):
        self.calls += 1
        return self.outs.pop(0)


def _ok(name):
    return (Attempt(name, "ok"), json.dumps({"verdict": "pass", "findings": []}))


def _task():
    return AR.AgentTask(name="dev-review", prompt="p", expect="json", required_keys=("verdict", "findings"), tools="read", tier="review")


def test_one_codex_account_limited_next_codex_account_takes_over(tmp_path, monkeypatch):
    # Red if: one rate-limited account drops the whole tier to claude (three accounts not exhausted)
    _codex = tmp_path
    pool = FakeCodexPool(tmp_path, names=("a", "b", "c"), tokens=("t1", "t2", "t3"))
    link, _ = _linked_exe(tmp_path, monkeypatch)
    run = CodexRun({"t1": codex_fail("You've hit your usage limit. Try again later."), "t2": codex_ok('{"verdict":"pass","findings":[]}'), "t3": codex_ok()})
    be = CX.CodexBackend(run, pick_fn=pool.pick, report_fn=pool.report, fault_fn=lambda s: {}, ok_fn=lambda: None)
    claude, agy = _B("claude"), _B("agy")
    res = AR.run_agent(_task(), {"codex": be, "claude": claude, "agy": agy}, chain=EP.review_chain())
    assert res.ok and res.backend == "codex" and [c["token"] for c in run.calls] == ["t1", "t2"] and claude.calls == agy.calls == 0


def test_three_codex_accounts_limited_falls_to_claude_then_agy(tmp_path, monkeypatch):
    # Red if: all three rate limited does not fall to claude / claude failure does not fall to agy / agy before claude / gives up before trying all three
    pool = FakeCodexPool(tmp_path, names=("a", "b", "c"), tokens=("t1", "t2", "t3"))
    _linked_exe(tmp_path, monkeypatch)
    lim = codex_fail("You've hit your usage limit. Try again later.")
    run = CodexRun({"t1": lim, "t2": lim, "t3": lim})
    be = CX.CodexBackend(run, pick_fn=pool.pick, report_fn=pool.report, fault_fn=lambda s: {}, ok_fn=lambda: None)
    claude, agy = _B("claude", (Attempt("claude", "rate_limited", "claude rate limited too"), "")), _B("agy", _ok("agy"))
    res = AR.run_agent(_task(), {"codex": be, "claude": claude, "agy": agy}, chain=EP.review_chain())
    assert res.ok and res.backend == "agy" and [c["token"] for c in run.calls] == ["t1", "t2", "t3"]
    assert [a.backend for a in res.attempts] == ["codex", "claude", "agy"] and claude.calls == 1
    codex_ok_claude = _B("claude", _ok("claude"))
    run.calls.clear()
    pool.cooled.clear()
    res2 = AR.run_agent(_task(), {"codex": be, "claude": codex_ok_claude, "agy": _B("agy")}, chain=EP.review_chain())
    assert res2.ok and res2.backend == "claude"


# ---------------- ⑤ previous failure reason goes into review output ----------------

def _repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(tmp_path)}

    def g(*a):
        return subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True, env=env)
    g("init", "-q", "-b", "main")
    (r / "src").mkdir()
    (r / "src" / "x.py").write_text("x = 1\n")
    g("add", "-A")
    g("commit", "-q", "-m", "init")
    (r / "src" / "x.py").write_text("x = 2\n")
    g("add", "-A")
    return r


def test_review_uses_configured_order_and_records_why_earlier_engines_failed(tmp_path, capsys):
    # Red if: review ignores the configured order (still REVIEW_CHAIN) / previous failure reason missing from Verdict / record / failure note (silent downgrade)
    r = _repo(tmp_path)
    seen = {}

    def fake(task, chain=None):
        seen["chain"] = chain
        return AR.AgentResult(ok=True, backend="claude", data={"verdict": "pass", "findings": []},
                              attempts=[Attempt("codex", "unavailable", "codex will not start on this machine: sandbox helper failed"),
                                        Attempt("claude", "ok")])
    v, p = RV.run(r, run_agent_fn=fake)
    assert seen["chain"] == ("codex", "claude", "agy") and v.ok and v.backend == "claude" and v.model == "claude-opus-5-6"
    assert len(v.fallbacks) == 1 and v.fallbacks[0].startswith("codex:unavailable") and "sandbox helper" in v.fallbacks[0]
    assert json.loads(p.read_text())["fallbacks"] == v.fallbacks


def test_review_all_engines_failed_message_carries_every_reason(tmp_path, monkeypatch):
    # Red if: when all three tiers fail, the note has only status names, not each tier's reason
    import gideon.dev.relay as RL
    monkeypatch.setattr(RL, "push_passive", lambda title, body, category="dev.session": "")      # all tiers failing pushes to Alex; stubbed
    r = _repo(tmp_path)

    def fake(task, chain=None):
        return AR.AgentResult(ok=False, attempts=[Attempt("codex", "unavailable", "sandbox will not start"), Attempt("claude", "failed", "rate limited"),
                                                  Attempt("agy", "failed", "not logged in")])
    v, _ = RV.run(r, run_agent_fn=fake)
    assert not v.ok and "sandbox will not start" in v.detail and "rate limited" in v.detail and "not logged in" in v.detail


# ---------------- locks added after dev-review round 1 ----------------

def test_broken_review_section_does_not_degrade_the_dispatch_order(tmp_path, monkeypatch):
    # Red if: a bad [dev_review] also pushes the validly configured dispatch order (auto / ops) back to the built-in steady state
    base = (ROOT / "config" / "engine_prefs.toml").read_text(encoding="utf-8")
    f = tmp_path / "p.toml"
    f.write_text(base.replace('chain = ["codex", "claude", "agy"]', 'chain = ["codex", "gemini"]'), encoding="utf-8")
    monkeypatch.setenv(EP.ENV, str(f))
    assert EP.load()["auto"]["steady"][0] == "agy" and EP.review_chain() == ("codex", "claude", "agy")


def test_signature_only_matches_codex_sandbox_errors_not_quotes_in_body():
    # Red if: rate limit / auth failures whose body quotes bwrap: / sandbox-exec: mid-text are taken as local faults (skipping pool judgement and switching)
    assert CF.signature('{"error":{"message":"You hit your usage limit; see log: bwrap: x sandbox-exec: y"}}') == ""
    assert CF.signature("some preamble\nfs sandbox helper failed with status 71: sandbox-exec: execvp() failed") != ""
    assert CF.signature("sandbox-exec: only quoted in a model message") == ""                              # bare words not accepted
    sig = CF.signature(SANDBOX_ERR + " token=" + TOK + " https://u:pw@h/x?k=1")
    assert TOK[:16] not in sig and "pw@h" not in sig                                           # the signature goes into the state file and alert body
    long_a, long_b = "fs sandbox helper failed " + "x" * 300 + " reason A", "fs sandbox helper failed " + "x" * 300 + " reason B"
    assert CF.signature(long_a) != CF.signature(long_b)                                                   # keeps the tail: different root causes do not share a count


def test_alert_is_marked_before_sending_so_a_reentrant_failure_cannot_alert_twice(tmp_path):
    # Red if: alert sent before persisting (the same fault recurs while sending → re-entrant alert / deadlock)
    st, seen = tmp_path / "s.json", []

    def notify(t, b):
        seen.append(bool(json.loads(st.read_text()).get("sending")))
        CF.note_fault("A", notify=lambda *a: seen.append("reentered") or True, host="h", path=st)   # simulate hitting the same fault while alerting
        return True
    CF.note_fault("A", notify=notify, host="h", path=st)
    CF.note_fault("A", notify=notify, host="h", path=st)
    assert seen == [True] and json.loads(st.read_text())["alerted"] is True and "sending" not in json.loads(st.read_text())


def test_alert_interrupted_before_sending_finishes_is_retried_after_the_stale_window(tmp_path):
    # Red if: a process killed mid-send leaves the "sending" mark blocking later alerts forever (or alerted recorded early)
    st = tmp_path / "s.json"
    t = [1000.0]
    got = []
    def notify(a, b):
        got.append(1)
        return True
    st.write_text(json.dumps({"sig": "A", "n": 1, "alerted": False, "sending": 1000.0}))      # simulate: killed mid-send last time
    t[0] = 1100.0
    CF.note_fault("A", notify=notify, host="h", path=st, now=lambda: t[0])
    assert got == []                                                                          # still inside the "sending" window: no resend
    t[0] = 1000.0 + CF.SENDING_STALE_S + 1
    CF.note_fault("A", notify=notify, host="h", path=st, now=lambda: t[0])
    assert got == [1]


def test_notify_exception_does_not_escape_and_leaves_alert_retryable(tmp_path):
    # Red if: a raising notify channel (sqlite3 / executor error) breaks bookkeeping, or it raised yet is recorded as sent
    st = tmp_path / "s.json"

    def boom(t, b):
        raise RuntimeError("notify channel broke")
    CF.note_fault("A", notify=boom, host="h", path=st)
    r2 = CF.note_fault("A", notify=boom, host="h", path=st)
    assert r2["alerted"] is False and "sending" not in json.loads(st.read_text())


def test_default_notify_goes_through_owner_dm_verbatim_over_ssh_on_friday(monkeypatch):
    # Red if: friday still uses the executor notify.owner_push (no friday in runs_on, refused, alert never sent) / uses an ordinary category the model may rewrite
    from gideon import hostid
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["input"] = argv, kw.get("input")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(CF.subprocess, "run", fake_run)
    monkeypatch.setattr(hostid, "host_id", lambda *a, **k: "friday")
    assert CF._default_notify("title", "body") is True
    assert seen["argv"][:2] == ["ssh", "server-remote"] and "gideon-owner-dm send --category shared.ops" in seen["argv"][2]
    assert seen["input"] == "body"
    monkeypatch.setattr(hostid, "host_id", lambda *a, **k: "server")
    CF._default_notify("title", "body")
    assert seen["argv"][0].endswith("gideon-owner-dm") and seen["argv"][1] == "send"
    monkeypatch.setattr(CF.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", ""))
    assert CF._default_notify("t", "b") is False


def test_bookkeeping_errors_never_change_the_result(tmp_path):
    # Red if: note_success / note_fault raise on a full disk / no permission, discarding a successful codex result and rerunning on another tier
    bad = tmp_path / "file"
    bad.write_text("x")
    p = bad / "sub" / "s.json"                                        # parent path is a file: cannot create the dir
    CF.note_success(path=p)
    assert CF.note_fault("A", notify=None, path=p) == {}


def test_sigill_heal_rerun_hitting_the_sandbox_fault_is_still_counted(tmp_path, monkeypatch):
    # Red if: hitting a sandbox fault on the rerun after SIGILL self-heal returns the internal local_fault state to the runner (skips count / alert)
    from gideon.agents import codexbin as CB
    _linked_exe(tmp_path, monkeypatch)
    pool = FakeCodexPool(tmp_path)
    calls = []

    def run(argv, **kw):
        calls.append(1)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, -4, "", "")
        return subprocess.CompletedProcess(argv, 1, SANDBOX_ERR, "")
    faults = []
    be = CX.CodexBackend(run, pick_fn=pool.pick, report_fn=pool.report, fault_fn=lambda sig: faults.append(sig) or {"n": 1},
                         ok_fn=lambda: None, heal_fn=lambda: CB.HealResult("rolled_back", current="0.175.0", bad="0.177.0"))
    att = be.run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    assert att.status == "unavailable" and len(faults) == 1 and faults[0]


def test_review_notes_are_scrubbed_and_failure_text_only_carries_the_failing_batch():
    # Red if: keys / tokens in backend errors written verbatim to review record and notification; on batch failure earlier batches' notes crowd out the failing one
    res = AR.AgentResult(ok=False, attempts=[Attempt("codex", "failed", "boom " + TOK + " tail")])
    notes = RV.fallback_notes(res)
    assert notes and TOK[:16] not in notes[0]
