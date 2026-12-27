# -*- coding: utf-8 -*-
"""A broken local codex binary (SIGILL) is not a broken account: after an auto-upgrade, codex dies with Illegal instruction (exit 132) on the first exec on a CPU
without AVX, every codex leg fails, and standalone/current has to be pointed back to the previous version.

Locked down: ① `is_sigill` recognizes -4 / 132 / the raw message; ② `probe` really starts a child to see whether SIGILL kills it; ③ `heal` rolls back to a working
version, pins it, reports each bad version once (reported again if reporting failed); codex pointing back to a bad version → repointed without probing, ⛔ no second report;
nothing to roll back to → report "no version to roll back to" once; ④ runner: SIGILL ⛔ reported to the pool / ⛔ account switch, retry the same account after healing; unfixable → unavailable, next tier takes over;
⑤ relay / dispatch: SIGILL → structured fault (kind=broken, no account), ⛔ no account cooldown, dispatch switches engine; the breaker DM does not say "account broken".
Manual: docs/design/codex-binary-guard.md.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gideon.agents import codex as CX
from gideon.agents import codexbin as CB
from gideon.agents import runner as AR
from gideon.dev import codexdev as CXD
from gideon.dev import dispatch as D
from gideon.dev import relay as R
from tests.test_account_fault import Pool, PoolAuth, AccountCodex, _relay
from tests.test_agents import NOW, TASK, _codex, _codex_exe, _pool, codex_ok
from tests.test_dispatch import SIDS, FakeGit, env  # fixture reuse (temp repo root + fake claude)

BAD, GOOD, OLD = "0.177.0-x86_64-unknown-linux-musl", "0.175.0-x86_64-unknown-linux-musl", "0.170.0-x86_64-unknown-linux-musl"


# ---------------- ① recognize SIGILL ----------------

@pytest.mark.parametrize("rc,text,want", [
    (-4, "", True),                        # subprocess killed by the signal
    (132, "", True),                       # wrapped in a shell / timeout
    (1, "/bin/bash: line 1: 124288 Illegal instruction (core dumped)", True),
    (None, "kernel: traps: tokio-rt-worker trap invalid opcode", True),
    (1, "unexpected status 401 Unauthorized", False),
    (0, "", False),
    (-9, "", False),                       # killed on timeout is not a broken binary
    (None, "", False),
])
def test_is_sigill(rc, text, want):
    # Red if: -4 / 132 not recognized (treated as an ordinary failure / account issue again), or 401 / timeout kill treated as a broken binary
    assert CB.is_sigill(rc, text) is want


# ---------------- ② probe: really start a child ----------------

def _script(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return p


def test_probe_real_subprocess_sigill_ok_and_alive(tmp_path):
    # Red if: a version killed by SIGILL judged runnable / an early-exit one (old version rejecting the flags) judged runnable and picked as rollback target /
    # a live one not killed (probe hangs)
    assert CB.probe(_script(tmp_path, "ill", "kill -ILL $$"), window_s=5)[0] == CB.SIGILL
    assert CB.probe(_script(tmp_path, "fail", "exit 1"), window_s=5)[0] == CB.ERROR
    verdict, why = CB.probe(_script(tmp_path, "alive", "echo '{\"type\":\"turn.started\"}'; exec sleep 30"), window_s=0.5)
    assert verdict == CB.OK and "survived" in why
    # alive but never reached turn.started (stuck at startup, not yet at the code that crashes): ⛔ not judged runnable
    assert CB.probe(_script(tmp_path, "stuck", "exec sleep 30"), window_s=0.5, startup_s=0.5)[0] == CB.ERROR
    assert CB.probe(tmp_path / "missing", window_s=1)[0] == CB.ERROR


def test_probe_window_starts_at_turn_started(tmp_path):
    # Red if: the window counts from process start — under load startup is slow (no turn within 8s seen), a good version judged error;
    # or a slow-starting bad version has the window closed after turn before crashing and is taken as rollback target
    slow_ok = _script(tmp_path, "slow_ok", "sleep 1; echo '{\"type\":\"turn.started\"}'; exec sleep 30")
    assert CB.probe(slow_ok, window_s=0.5, startup_s=10)[0] == CB.OK
    # keep window_s=5 (same as above): on Ubuntu server apport takes ~1.6s of python startup on SIGILL, window_s=1 would time out and misjudge OK;
    # startup sleeps 5.5s > window_s=5, so a window wrongly counted from process start is already over when turn.started arrives and returns OK (keeps the teeth)
    slow_bad = _script(tmp_path, "slow_bad", "sleep 5.5; echo '{\"type\":\"turn.started\"}'; sleep 0.2; kill -ILL $$")
    assert CB.probe(slow_bad, window_s=5, startup_s=15)[0] == CB.SIGILL


def test_probe_argv_is_offline():
    # Red if: the probe round's provider no longer points at a dead local port (would really go out / use up a model call)
    argv = CB.probe_argv("/x/codex")
    assert argv[:2] == ["/x/codex", "exec"] and "127.0.0.1:9" in " ".join(argv) and argv[-1] == "-"


# ---------------- ③ heal: roll back, pin, report once ----------------

def _install(tmp_path: Path, rels=(BAD, GOOD, OLD), current=BAD) -> Path:
    root = tmp_path / "standalone"
    for r in rels:
        b = root / "releases" / r / "bin"
        b.mkdir(parents=True)
        (b / "codex").write_text("")
    os.symlink(str(root / "releases" / current), str(root / "current"))
    return root


class Probe:
    def __init__(self, bad=(BAD,)):
        self.bad, self.calls = set(bad), []

    def __call__(self, exe):
        rel = Path(exe).parents[1].name
        self.calls.append(rel)
        return (CB.SIGILL, "rc=-4") if rel in self.bad else (CB.OK, "survived")


class Notes(list):
    def __init__(self, ok=True):
        super().__init__()
        self.ok = ok

    def __call__(self, title, body):
        self.append((title, body))
        return self.ok


def _heal(root, tmp_path, probe, notes, **kw):
    return CB.heal(root, state_path=tmp_path / "guard" / "state.json", probe_fn=probe, notify=notes,
                   host="server", now=lambda: NOW, **kw)


def test_heal_rolls_back_to_newest_working_and_reports_once(tmp_path):
    # Red if: bad version not rolled back / rolled back to the older 0.170 instead of 0.175 / not read back / not reported / report not in plain words (host, version, rollback target)
    root, probe, notes = _install(tmp_path), Probe(), Notes()
    r = _heal(root, tmp_path, probe, notes)
    assert r.action == "rolled_back" and r.fixed and CB.current_release(root) == GOOD
    assert probe.calls == [BAD, GOOD]                              # newest to oldest, stop at the first that runs
    assert len(notes) == 1
    title, body = notes[0]
    assert "server" in title and "0.177.0" in title and "0.175.0" in title and "Illegal instruction" in body
    st = CB.load_state(tmp_path / "guard" / "state.json")
    assert st["bad"][BAD]["rolled_back_to"] == GOOD and st["bad"][BAD]["notified"] is True


def test_heal_pins_bad_version_when_codex_points_back(tmp_path):
    # Red if: not repointed after codex points back to 0.177.0 itself (pin not holding) / the bad version probed again / reported again
    root, probe, notes = _install(tmp_path), Probe(), Notes()
    _heal(root, tmp_path, probe, notes)
    os.unlink(root / "current")
    os.symlink(str(root / "releases" / BAD), str(root / "current"))     # simulate the auto-update switching back
    probe.calls.clear()
    r = _heal(root, tmp_path, probe, notes, force_probe=False)
    assert r.action == "repinned" and CB.current_release(root) == GOOD
    assert BAD not in probe.calls and len(notes) == 1


def test_heal_leaves_working_current_alone(tmp_path):
    # Red if: repoints / reports although current runs; probes although the scheduled job has no --probe (wastes 8s)
    root, probe, notes = _install(tmp_path, current=GOOD), Probe(), Notes()
    assert _heal(root, tmp_path, probe, notes).action == CB.OK and CB.current_release(root) == GOOD
    assert notes == [] and probe.calls == [GOOD]
    probe.calls.clear()
    assert _heal(root, tmp_path, probe, notes, force_probe=False).action == CB.OK and probe.calls == []


def test_heal_no_working_version_reports_once_and_retries_failed_notice(tmp_path):
    # Red if: nothing reported when there is nothing to roll back to / reported on every check / never reported again after a failed report (chat down)
    root, probe, notes = _install(tmp_path, rels=(BAD,)), Probe(), Notes(ok=False)
    r = _heal(root, tmp_path, probe, notes)
    assert r.action == "no_good" and CB.current_release(root) == BAD and len(notes) == 1
    assert "没有能退回" in notes[0][0]
    notes.ok = True
    _heal(root, tmp_path, probe, notes, force_probe=False)             # not delivered last time → sent now
    _heal(root, tmp_path, probe, notes, force_probe=False)             # delivered → no more
    assert len(notes) == 2


def test_heal_skips_other_bad_versions_without_extra_notice(tmp_path):
    # Red if: an old bad version spotted along the way is taken as rollback target / reported separately
    root, probe, notes = _install(tmp_path), Probe(bad=(BAD, GOOD)), Notes()
    r = _heal(root, tmp_path, probe, notes)
    assert r.action == "rolled_back" and CB.current_release(root) == OLD and len(notes) == 1
    assert set(CB.load_state(tmp_path / "guard" / "state.json")["bad"]) == {BAD, GOOD}


def test_heal_not_standalone_install(tmp_path):
    # Red if: on mac / hosts without standalone the check errors or changes things
    assert CB.heal(tmp_path / "nope", state_path=tmp_path / "s.json", probe_fn=Probe(), notify=Notes()).action == \
        "no_install"


# ---------------- ④ runner: ⛔ report to the pool, ⛔ switch account ----------------

class SigillRun:
    """Fake codex: killed by SIGILL the first n times (rc=-4, no output), answers normally afterwards."""

    def __init__(self, n=1):
        self.n, self.calls = n, []

    def __call__(self, argv, **kw):
        auth = json.loads((Path(kw["env"]["CODEX_HOME"]) / "auth.json").read_text())
        self.calls.append(auth["tokens"]["access_token"])
        if len(self.calls) <= self.n:
            return subprocess.CompletedProcess(argv, -4, "", "")
        return subprocess.CompletedProcess(argv, 0, codex_ok(), "")


@pytest.fixture
def reports(monkeypatch):
    got = []
    monkeypatch.setattr(CX.CodexBackend, "_report", lambda self, choice, outcome, reason="": got.append(outcome))
    return got


def test_runner_sigill_heals_and_retries_same_account(tmp_path, monkeypatch, reports):
    # Red if: SIGILL treated as an account problem (limited / auth_failed reported, account cooled) / next account tried / no retry after healing
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = SigillRun(n=1)
    be = _codex(run, pool)
    healed = []
    be.heal_fn = lambda: healed.append(1) or CB.HealResult("rolled_back", current=GOOD, bad=BAD)
    att, text = be.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and text == '{"verdict":"benign"}'
    assert run.calls == ["acc-1", "acc-1"] and healed == [1]
    assert reports == ["ok"]                                           # no limited / auth_failed


def test_runner_sigill_unfixable_is_unavailable_without_burning_accounts(tmp_path, monkeypatch, reports):
    # Red if: when unfixable, every account is tried (all crash) / accounts cooled / status not unavailable (runner does not drop to the next tier)
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = SigillRun(n=99)
    be = _codex(run, pool)
    be.heal_fn = lambda: CB.HealResult("no_good", current=BAD, bad=BAD)
    att = be.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "Illegal instruction" in att.detail and "no_good" in att.detail
    assert run.calls == ["acc-1"] and reports == []


# ---------------- ⑤ relay / dispatch ----------------

def _sigill_round(cx):
    def run(argv, prompt, env, cwd, out_path, timeout, popen=None):
        cx.ran.append(cx.auth.account)
        out_path.write_text(json.dumps({"type": "turn.started"}) + "\n")
        return 132                         # run_round turns SIGILL's -4 into 132 (see the next test)
    return run


class _Proc:
    def __init__(self, rc):
        self.returncode, self.pid = rc, 0

    def communicate(self, input=None, timeout=None):
        return "", ""


def test_run_round_reports_sigill_as_132_not_relay_sentinel(tmp_path):
    # Red if: run_round returns -4 as is (relay reads -4 as "dev credential cannot be renewed" → writes blocked: dev cred, SIGILL swallowed)
    out = tmp_path / "run.json"
    assert CXD.run_round(["codex"], "p", {}, tmp_path, out, 10, popen=lambda *a, **k: _Proc(-4)) == 132
    assert CXD.run_round(["codex"], "p", {}, tmp_path, out, 10, popen=lambda *a, **k: _Proc(1)) == 1


def test_relay_sigill_is_broken_fault_not_account(tmp_path, monkeypatch):
    # Red if: codex killed by SIGILL on resume and relay cools / switches accounts and hits again / leaves no kind=broken fault (dispatch cannot switch engine)
    pool = Pool()
    auth = PoolAuth(tmp_path / "h", pool)
    auth.pick()
    cx = AccountCodex(tmp_path / "h", auth, bad=())
    monkeypatch.setattr(CXD, "run_round", _sigill_round(cx))
    rl = _relay(tmp_path, "cb-1", auth, cx)
    healed = []
    rl.heal_binary = lambda: healed.append(1) or CB.HealResult("rolled_back", current=GOOD, bad=BAD)
    rl.own_last_uuid = "u0"
    why = rl._resume_and_check("test", "u0")
    assert why == "blocked: auth" and healed == [1]
    assert rl.fault["kind"] == CB.BROKEN and rl.fault["account"] == "" and rl.fault["engine"] == "codex"
    assert pool.reports == [] and cx.ran == ["codex_a"]
    kind, note = R.marker(rl.sdir)
    assert kind == R.BLOCKED and R.ACCOUNT_TAG in note


def test_relay_binary_fault_ignores_claude_and_normal_exit(tmp_path):
    # Red if: a Claude session / normal exit also treated as a broken local codex
    rl = R.Relay(session_id="cb-2", cwd=tmp_path, config_dir=tmp_path, sleep=lambda s: None)
    assert rl.binary_fault(-4) is False and rl.fault is None
    pool = Pool()
    auth = PoolAuth(tmp_path / "h", pool)
    rl2 = _relay(tmp_path, "cb-3", auth, AccountCodex(tmp_path / "h", auth))
    rl2.heal_binary = lambda: None
    assert rl2.binary_fault(1) is False and rl2.binary_fault(0) is False and rl2.fault is None
    assert rl2.binary_fault(132) is True and "self-heal did not run" in rl2.fault["detail"]


def test_breaker_text_for_broken_binary_does_not_blame_account():
    # Red if: after two items hit SIGILL the breaker DM says "codex account … broken" and asks the owner to log in again (the account is fine)
    out = D.Outcome("bl-1", D.UNVERIFIED, "x", "s", fault={"engine": "codex", "account": "", "kind": "broken",
                                                          "detail": "local codex binary crashed"})
    head, body = D.breaker_text("account:codex::broken", ["bl-1", "bl-2"], 2, out, None)
    assert "程序" in head and "号没坏" in body and "重新登录" not in body
    assert D.account_sig(out.fault) == "account:codex::broken"


def test_dispatch_first_codex_run_sigill_switches_engine_without_cooling(tmp_path, monkeypatch):
    # Red if: codex killed by SIGILL on the first round (thread / rollout already written) → account cooled / switched and restarted (every one crashes) / no broken fault,
    # dispatch resumes in relay, crashes again, finally parks and pushes the owner
    from tests.test_codex_dev import TID, TwoAccounts, _rollout
    wt = tmp_path / "wt"
    wt.mkdir()
    home = tmp_path / "home"
    calls = []

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        calls.append(env.get("CODEX_HOME"))
        out_path.write_text(json.dumps({"type": "thread.started", "thread_id": TID}) + "\n")
        _rollout(home, TID, {"type": "task_started"})
        return 132
    monkeypatch.setattr(CXD, "run_round", fake_round)
    auth = TwoAccounts(home)
    cs = CXD.CodexSession(home=home, worktree=wt, model="m", sdir=R.session_dir("cb-4"), auth=auth)
    rl = R.Relay(session_id="cb-4", cwd=wt, config_dir=tmp_path, codex=cs, auth=auth, sleep=lambda s: None)
    healed = []
    rl.heal_binary = lambda: healed.append(1) or CB.HealResult("rolled_back", current=GOOD, bad=BAD)
    assert D.Dispatcher(root=tmp_path)._first_run_codex(rl, "do it", wt) == 132
    assert len(calls) == 1 and healed == [1]
    assert not any(c.startswith(("limited", "auth")) for c in auth.calls)
    assert rl.fault["kind"] == CB.BROKEN and rl.fault["engine"] == "codex" and rl.fault["account"] == ""


def test_dispatch_broken_first_run_with_session_file_is_redispatched_not_relayed(env, monkeypatch):
    # Red if: first round SIGILL but session file already written → dispatch still resumes in relay (crashes again) / parks it as a stuck item and pushes the owner,
    # instead of redispatching on another engine with the account-fault queue breaker
    it = env.bl.add("codex crashed", auto=True)
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS)
    watched = []
    monkeypatch.setattr(d, "_watch", lambda rl: watched.append(rl.session_id) or "blocked: x")

    def first_run(rl, prompt, cwd):
        rl.sdir.mkdir(parents=True, exist_ok=True)
        sf = rl.sdir / "session.jsonl"
        sf.write_text("{}\n")
        rl._session_file = sf
        rl.fault = {"engine": "codex", "account": "", "account_id": "", "kind": CB.BROKEN, "detail": "crashed"}
        return 132
    monkeypatch.setattr(d, "_first_run", first_run)
    [out] = d.run(it.id)
    assert watched == []
    assert out.result == D.DEFERRED and R.ACCOUNT_TAG in out.detail, out
    assert D.parked_ids() == set() and env.bl.get(it.id).status == "open"



# ---------------- review round 1 ----------------

def test_probe_strips_proxy_env(tmp_path, monkeypatch):
    # Red if: the probe child inherits HTTP(S)_PROXY and the dead-port request goes out through the proxy (breaks "offline probe")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    seen = {}

    class P:
        pid = 0
        stdin = None

        def poll(self):
            return 1

    def popen(argv, **kw):
        seen.update(kw["env"])
        return P()
    CB.probe("/x/codex", popen=popen, window_s=1)
    assert not any(k.lower() in ("https_proxy", "http_proxy") for k in seen) and "127.0.0.1" in seen["NO_PROXY"]


def test_heal_skips_candidate_that_exits_early(tmp_path):
    # Red if: an old version that rejects the probe flags and exits at once is taken as a runnable rollback target (global current points at a version that cannot run)
    root, notes = _install(tmp_path), Notes()

    def probe(exe):
        rel = Path(exe).parents[1].name
        return {BAD: (CB.SIGILL, "rc=-4"), GOOD: (CB.ERROR, "rc=2")}.get(rel, (CB.OK, "survived"))
    r = _heal(root, tmp_path, probe, notes)
    assert r.action == "rolled_back" and CB.current_release(root) == OLD
    assert set(CB.load_state(tmp_path / "guard" / "state.json")["bad"]) == {BAD}      # ERROR is not pinned as a bad version


def test_heal_does_not_override_codex_switching_during_probe(tmp_path):
    # Red if: codex upgrades itself to a runnable version while candidates are probed, and repoint still downgrades it unconditionally
    root, notes = _install(tmp_path, rels=(BAD, GOOD, "0.178.0-x")), Notes()

    def probe(exe):
        rel = Path(exe).parents[1].name
        if rel == "0.178.0-x":                                          # first candidate: codex switches to it while probing
            os.unlink(root / "current")
            os.symlink(str(root / "releases" / "0.178.0-x"), str(root / "current"))
            return CB.SIGILL, "rc=-4"
        return (CB.SIGILL, "rc=-4") if rel == BAD else (CB.OK, "survived")
    os.unlink(root / "current")
    os.symlink(str(root / "releases" / BAD), str(root / "current"))
    r = _heal(root, tmp_path, probe, notes)
    assert r.action == "changed" and CB.current_release(root) == "0.178.0-x" and notes == []


def test_heal_retries_failed_notice_even_after_rollback_is_healthy(tmp_path):
    # Red if: rollback succeeded but the notice was not sent, then current is healthy → the check returns early and it is never sent
    root, probe, notes = _install(tmp_path), Probe(), Notes(ok=False)
    assert _heal(root, tmp_path, probe, notes).action == "rolled_back" and len(notes) == 1
    notes.ok = True
    r = _heal(root, tmp_path, probe, notes, force_probe=False)
    assert r.action == CB.OK and r.notified and len(notes) == 2 and "已自动退回 0.175.0" in notes[1][0]
    _heal(root, tmp_path, probe, notes, force_probe=False)
    assert len(notes) == 2


def test_heal_records_bad_version_before_repoint(tmp_path):
    # Red if: the pin record is written only after repoint + notice finish, and lost when killed midway (here: the candidate probe raises)
    root, notes = _install(tmp_path), Notes()

    def probe(exe):
        if Path(exe).parents[1].name == BAD:
            return CB.SIGILL, "rc=-4"
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        _heal(root, tmp_path, probe, notes)
    assert BAD in CB.load_state(tmp_path / "guard" / "state.json")["bad"]


def test_usable_exe_swaps_pinned_bad_release_for_current(tmp_path):
    # Red if: GIDEON_CODEX_BIN is pinned to a bad release path; healing changes current but the retry still runs the bad path
    root = _install(tmp_path, current=GOOD)
    assert CB.usable_exe(str(CB.exe_of(root, BAD)), root) == str(root / "current" / "bin" / "codex")
    assert CB.usable_exe(str(CB.exe_of(root, GOOD)), root) == str(CB.exe_of(root, GOOD))
    other = tmp_path / "elsewhere" / "codex"
    assert CB.usable_exe(str(other), root) == str(other)


def test_runner_does_not_rerun_side_effect_task_after_sigill(tmp_path, monkeypatch, reports):
    # Red if: a write / device tier that crashed is rerun as is after healing (crash after the tool wrote → the same write runs twice)
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = SigillRun(n=1)
    be = _codex(run, pool)
    be.heal_fn = lambda: CB.HealResult("rolled_back", current=GOOD, bad=BAD)
    att = be.run(AR.AgentTask(**TASK, tools="write"), cwd=tmp_path)
    att = att[0] if isinstance(att, tuple) else att
    assert att.status == "unavailable" and run.calls == ["acc-1"] and reports == []


def test_dispatch_broken_first_run_still_verifies_ownership(env, monkeypatch):
    # Red if: first-round crash returns without verification → `_last_kinds` empty, so out-of-bounds changes pushed by a domain session before the crash pass via engine redispatch
    it = env.bl.add("codex crashed but out-of-bounds change landed", auto=True)
    d = env.dispatcher(FakeGit(), notify=False, sids=SIDS)
    verified = []
    monkeypatch.setattr(d, "verify", lambda item, wt, ops=False: verified.append(item) or
                        D.Verdict(D.UNVERIFIED, "out of bounds", [D.Problem(D.NO_OWNER, "changed someone else's")]))

    def first_run(rl, prompt, cwd):
        rl.fault = {"engine": "codex", "account": "", "account_id": "", "kind": CB.BROKEN, "detail": "crashed"}
        return 132
    monkeypatch.setattr(d, "_first_run", first_run)
    [out] = d.run(it.id)
    assert verified and out.result != D.DEFERRED and R.ACCOUNT_TAG not in out.detail



# ---------------- review round 2 ----------------

def test_probe_kills_process_group_even_on_early_exit(tmp_path):
    # Red if: the process group is not cleared when the probe process exits early, leaving its background child (a sleep here) running
    pidfile = tmp_path / "child.pid"
    script = _script(tmp_path, "spawner", f"sleep 30 & echo $! > {pidfile}; exit 3")
    assert CB.probe(script, window_s=5)[0] == CB.ERROR
    pid = int(pidfile.read_text())
    import time as _t
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        _t.sleep(0.1)
    else:
        pytest.fail("the child spawned by the probe was not cleared")


def test_heal_probe_error_on_current_is_not_fixed(tmp_path):
    # Red if: current cannot be probed (file gone / rejects flags) yet ok / fixed=True is returned and the runner reruns on that
    root, notes = _install(tmp_path, current=GOOD), Notes()
    r = _heal(root, tmp_path, lambda exe: (CB.ERROR, "cannot start"), notes)
    assert r.action == "probe_error" and not r.fixed and CB.current_release(root) == GOOD and notes == []


def test_pending_notice_uses_version_codex_switched_to(tmp_path):
    # Red if: codex switches itself to a runnable version during the probe (no rollback target recorded), and the healthy check later sends "no version to roll back to"
    root, notes = _install(tmp_path, rels=(BAD, GOOD, "0.178.0-x")), Notes()
    os.unlink(root / "current")
    os.symlink(str(root / "releases" / BAD), str(root / "current"))

    def probe(exe):
        rel = Path(exe).parents[1].name
        if rel == "0.178.0-x":
            os.unlink(root / "current")
            os.symlink(str(root / "releases" / GOOD), str(root / "current"))
            return CB.ERROR, "rc=2"
        return (CB.SIGILL, "rc=-4") if rel == BAD else (CB.OK, "survived")
    assert _heal(root, tmp_path, probe, notes).action == "changed" and notes == []
    r = _heal(root, tmp_path, probe, notes, force_probe=False)
    assert r.notified and len(notes) == 1 and "没有能退回" not in notes[0][0] and "0.175.0" in notes[0][0]


def test_runner_failure_text_quoting_illegal_instruction_is_not_broken(tmp_path, monkeypatch, reports):
    # Red if: codex runs fine and only the failure body quotes "Illegal instruction", yet it is healed as a broken binary, skipping the normal classification
    from tests.test_agents import CodexRun, codex_fail
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_fail("tool output: Illegal instruction (core dumped)"), "acc-2": codex_ok()})
    be = _codex(run, pool)
    be.heal_fn = lambda: pytest.fail("should not heal")
    att = be.run(AR.AgentTask(**TASK), cwd=tmp_path)
    att = att[0] if isinstance(att, tuple) else att
    assert att.status == "failed"


def test_relay_sigill_after_done_marker_keeps_done(tmp_path, monkeypatch):
    # Red if: the resumed session wrote the DONE marker then codex crashed → overwritten with blocked: auth, dispatch demotes the finished item to unverified
    pool = Pool()
    auth = PoolAuth(tmp_path / "h", pool)
    auth.pick()
    cx = AccountCodex(tmp_path / "h", auth, bad=())
    rl = _relay(tmp_path, "cb-5", auth, cx)

    def run(argv, prompt, env, cwd, out_path, timeout, popen=None):
        R.write_marker(rl.session_id, R.DONE, "finished")
        return 132
    monkeypatch.setattr(CXD, "run_round", run)
    rl.heal_binary = lambda: None
    why = rl._resume_and_check("test", "u0")
    assert why.startswith(R.DONE) and R.marker(rl.sdir)[0] == R.DONE


def test_dispatch_broken_first_run_already_verified_is_verified(env, monkeypatch):
    # Red if: done and verified before the first-round crash, yet forced UNVERIFIED → failure handling, normal cleanup skipped
    it = env.bl.add("finished before codex crashed", auto=True)
    d = env.dispatcher(FakeGit(), notify=False, sids=SIDS)
    monkeypatch.setattr(d, "verify", lambda item, wt, ops=False: D.Verdict(D.VERIFIED, "ok"))
    cleaned = []
    monkeypatch.setattr(d, "cleanup", lambda item_id: cleaned.append(item_id) or "")

    def first_run(rl, prompt, cwd):
        rl.fault = {"engine": "codex", "account": "", "account_id": "", "kind": CB.BROKEN, "detail": "crashed"}
        return 132
    monkeypatch.setattr(d, "_first_run", first_run)
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and cleaned == [it.id]


def test_cron_entry_runs_like_cron(tmp_path):
    # Red if: the services.toml command reverts to `-m gideon.agents.codexbin` (interpreter entry without the src path,
    # ModuleNotFoundError on the first cron run) / the thin shell cannot import main
    import tomllib
    root = Path(__file__).resolve().parents[1]
    svc = next(x for x in tomllib.loads((root / "config/services.toml").read_text(encoding="utf-8"))["service"]
               if x["id"] == "codex-binary-guard")
    argv = svc["command"].split()
    assert "-m" not in argv
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([str(root / argv[0]), str(root / argv[1]), "--help"], cwd=str(tmp_path), env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "--probe" in p.stdout, p.stderr
