# -*- coding: utf-8 -*-
"""agy dev sessions (bl-e7e4d67e Phase 2): the agy engine of dispatch / relay / ask. Guide docs/design/agy-dev.md.

agy output samples follow what 1.5.30 really prints (a quota-exhausted run): one line of result JSON on stdout
`{"conversation_id","status":"ERROR","response":"","error":"…Resets in 9h42m31s.","finished_reason":"error"}`,
stderr `error: …` + `AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,…}`, rc 3;
`--log-file` contains "Created conversation <id>". All fake subprocesses / fake pool, no real agy.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon.agents import codex as CX
from gideon.agents import enginepref as EP
from gideon.agents import poolclient as PC
from tests import agyfake as AF
from gideon.agents.modeltiers import ModelTierError
from gideon.dev import agydev as AD

pytestmark = pytest.mark.usefixtures("agy_io")

BEFORE_END = EP.claude_first_until() - 60.0
AFTER_END = EP.claude_first_until() + 60.0
BEFORE_DT = datetime.fromtimestamp(BEFORE_END, timezone.utc)
AFTER_DT = datetime.fromtimestamp(AFTER_END, timezone.utc)


def pool_says(monkeypatch, *, claude_gone=False, codex_main_gone=False):
    """The pool's account table right now (replaces the old local retire table): `claude_gone` = no usable Claude account at all; `codex_main_gone` = main Codex account `codex` retired.
    Returns a mutable state dict (two halves of one test switch views with the same function)."""
    st = {"claude_gone": claude_gone, "codex_main_gone": codex_main_gone}

    def usable_names(family, **kw):
        if family == "claude":
            return frozenset() if st["claude_gone"] else frozenset({"claude_all", "claude"})
        if family == "codex":
            return frozenset({"codex_a", "codex_b"} | (set() if st["codex_main_gone"] else {"codex"}))
        return None
    monkeypatch.setattr(PC, "usable_names", usable_names)
    return st
from gideon.dev import ask as A
from gideon.dev import codexdev as CXD
from gideon.dev import devcred as DC
from gideon.dev import devengine as DE
from gideon.dev import dispatch as D
from gideon.dev import hooks
from gideon.dev import quota as Q
from gideon.dev import relay as R
from tests.test_codex_dev import FakeAuth, _linked, _specialist, fake_codex
from tests import test_dispatch as TD
from tests.test_dispatch import SID, FakeGit, item_file

#: the repo's real agy hook config (the fake worktree / repo root needs it for hooks_problem to pass)
REAL_HOOKS = (Path(__file__).resolve().parents[1] / ".agents" / "hooks.json").read_text(encoding="utf-8")


def _hooks(d: Path) -> Path:
    (d / ".agents").mkdir(parents=True, exist_ok=True)
    (d / ".agents" / "hooks.json").write_text(REAL_HOOKS, encoding="utf-8")
    return d

env = TD.env  # reuse the fixture (temp repo root + fake claude)

CID = "00000000-0000-4000-8000-0000000000a8"
CID2 = "00000000-0000-4000-8000-0000000000a9"
QUOTA_ERR = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 9h42m31s."
QUOTA_STDOUT = json.dumps({"conversation_id": CID, "status": "ERROR", "response": "", "error": QUOTA_ERR,
                           "duration_seconds": 5.7, "num_turns": 1, "finished_reason": "error"})
QUOTA_STDERR = ("error: " + QUOTA_ERR + "\nAGY_ERROR: " + json.dumps(
    {"short_error": "RESOURCE_EXHAUSTED (code 429): " + QUOTA_ERR, "status": "RESOURCE_EXHAUSTED",
     "error_code": 429, "code_kind": "http", "retryable": True}))
OK_STDOUT = json.dumps({"conversation_id": CID, "status": "SUCCESS", "response": "done", "finished_reason": "stop"})


@pytest.fixture(autouse=True)
def _agy_home(tmp_path, monkeypatch):
    home = tmp_path / "agy-home"
    (home / "conversations").mkdir(parents=True)
    monkeypatch.setenv(AD.HOME_ENV, str(home))
    return home


def _run_out(path: Path, *lines: str, started: float = 1_800_000_000.0, rc: int | None = 0) -> Path:
    rows = [json.dumps({"type": "gideon.run_started", "at": started}), *lines]
    if rc is not None:
        rows.append(json.dumps({"type": AD.RUN_ENDED, "rc": rc, "at": started + 6}))
    path.write_text("\n".join(rows) + "\n")
    return path


# ---------------- start / resume command lines ----------------

def test_argv_prompt_last_agent_on_resume_and_effort_rules(tmp_path):
    # Red if: -p isn't last (agy takes a later --agent as the prompt) / resume without --agent (hook can't identify) / resume without --conversation
    #           (new session, context lost) / model name with built-in effort still gets --effort (agy refuses) / xhigh not capped / banned model starts
    s = AD.AgySession(worktree=tmp_path, agent="gideon-dev", model="claude-opus-5-5-high", effort="high",
                      sdir=tmp_path / "sd")
    first = s.first_argv("do the work")
    assert first[0] == "agy" and first[-2:] == ["-p", "do the work"] and "--effort" not in first
    assert first[first.index("--agent") + 1] == "gideon-dev" and "--dangerously-skip-permissions" in first
    assert first[first.index("--output-format") + 1] == "json" and "--log-file" in first
    assert "--conversation" not in first
    s.conversation_id = CID
    res = s.resume_argv("carry on")
    assert res[1:3] == ["--conversation", CID] and res[-2:] == ["-p", "carry on"] and "--agent" in res
    plain = AD.AgySession(worktree=tmp_path, agent="x", model="gemini-4-neon", effort="xhigh")
    assert plain.first_argv("p")[plain.first_argv("p").index("--effort") + 1] == "high"
    capped = AD.AgySession(worktree=tmp_path, agent="x", model="gemini-4-neon-xhigh")
    assert capped.model == "gemini-4-neon-high"
    with pytest.raises(ModelTierError):
        AD.AgySession(worktree=tmp_path, agent="x", model="astra-1")
    fresh = AD.AgySession(worktree=tmp_path, agent="x")                 # no session id: start a new one, ⛔ -c (someone else's latest session on this machine)
    assert "-c" not in fresh.resume_argv("x") and "--continue" not in fresh.resume_argv("x")


def test_env_strips_outer_session_and_keys_and_marks_headless(tmp_path):
    # Red if: started inside another agy / codex, the outer session id leaks into the child (receipt on the wrong session) / a pay-as-you-go key carries over / no headless flag
    s = AD.AgySession(worktree=tmp_path, agent="gideon-dev")
    env = s.env({"ANTIGRAVITY_CONVERSATION_ID": "outer", "CODEX_THREAD_ID": "t", "GIDEON_SESSION": "x",
                 "GEMINI_API_KEY": "k", "PATH": "/bin", "GIDEON_DISPATCH_SESSION": SID})
    assert env == {"PATH": "/bin", "GIDEON_DISPATCH_SESSION": SID, "GIDEON_AGY_HEADLESS": "1"}
    assert R.apply_env(env, {"GEMINI_API_KEY": "", "X": "1"}) == {**env, "X": "1"}
    assert R.apply_env({**env, "GEMINI_API_KEY": "k"}, {"GEMINI_API_KEY": ""}) == env


def test_capture_conversation_from_stdout_then_log(tmp_path):
    # Red if: the agy-issued session id can't be read (resume can't attach); --log-file not read when stdout lacks it; id not persisted (lost across processes)
    sd = tmp_path / "sd"
    sd.mkdir()
    s = AD.AgySession(worktree=tmp_path, agent="a", sdir=sd)
    out = _run_out(sd / "run-000.json", QUOTA_STDOUT, QUOTA_STDERR, rc=3)
    assert s.capture(out) == CID and json.loads((sd / AD.SESSION_FILE).read_text())["conversation_id"] == CID
    s2 = AD.AgySession(worktree=tmp_path, agent="a", sdir=sd)
    s2.load()
    assert s2.conversation_id == CID
    sd2 = tmp_path / "sd2"
    sd2.mkdir()
    (sd2 / "agy-run-000.log").write_text(f"I1212 printmode.go:213] Print mode: starting\nI server.go:1432] Created conversation {CID2} (backend=X)\n")
    s3 = AD.AgySession(worktree=tmp_path, agent="a", sdir=sd2)
    assert s3.capture(_run_out(sd2 / "run-000.json", "plain text", rc=1)) == CID2


# ---------------- state probing ----------------

def test_session_state_from_run_output(tmp_path, _agy_home):
    # Red if: success not ENDED / quota hit not LIMITED or reset time not computed from the round end (error moment) + "Resets in" / auth failure as transient /
    #           context blowup as transient (endless resume) / process still running (no run_ended) judged failed and resumed (two processes writing one session)
    db = _agy_home / "conversations" / f"{CID}.db"
    db.write_bytes(b"x")
    t0 = 1_800_000_000.0
    assert AD.session_state(db, _run_out(tmp_path / "ok.json", OK_STDOUT)).state == Q.ENDED
    lim = AD.session_state(db, _run_out(tmp_path / "q.json", QUOTA_STDOUT, QUOTA_STDERR, started=t0, rc=3))
    assert lim.state == Q.LIMITED and lim.resets_at == datetime.fromtimestamp(t0 + 6 + 9 * 3600 + 42 * 60 + 31, timezone.utc)
    auth = json.dumps({"conversation_id": CID, "status": "ERROR", "error": "authentication required, run 'agy' to log in"})
    assert AD.session_state(db, _run_out(tmp_path / "a.json", auth, rc=1)).state == Q.AUTH
    fat = json.dumps({"conversation_id": CID, "status": "ERROR", "error": "prompt is too long: maximum context exceeded"})
    assert AD.session_state(db, _run_out(tmp_path / "f.json", fat, rc=1)).state == Q.FATAL
    tr = json.dumps({"conversation_id": CID, "status": "ERROR", "error": "transport error: connection reset"})
    assert AD.session_state(db, _run_out(tmp_path / "t.json", tr, rc=1)).state == Q.TRANSIENT
    assert AD.session_state(db, _run_out(tmp_path / "run.json", rc=None)).state == Q.ACTIVE
    assert AD.session_state(None, None).state == Q.EMPTY
    crash = AD.session_state(db, _run_out(tmp_path / "c.json", "panic: boom", rc=2))
    assert crash.state == Q.TRANSIENT and "panic" in crash.detail
    # review: result JSON written before the process ends (no run_ended) → still ACTIVE (⛔ early quota / end verdict); non-zero exit + answer ≠ success
    assert AD.session_state(db, _run_out(tmp_path / "half.json", QUOTA_STDOUT, rc=None)).state == Q.ACTIVE
    assert AD.session_state(db, _run_out(tmp_path / "nz.json", OK_STDOUT, rc=1)).state != Q.ENDED
    # API keys echoed in error summaries are masked (pool key slot; detail goes into pool reports / events)
    leak = json.dumps({"conversation_id": CID, "status": "ERROR", "error": "bad key AIzaSyA1234567890abcdefghijKLMNOPQRSTU"})
    assert "AIza" not in AD.session_state(db, _run_out(tmp_path / "k.json", leak, rc=1)).detail
    # uuid: changes when the session .db (incl. -wal) changes (someone continued in an interactive agy → relay yields)
    u1 = AD.session_state(db, tmp_path / "ok.json").uuid
    (_agy_home / "conversations" / f"{CID}.db-wal").write_bytes(b"more")
    assert AD.session_state(db, tmp_path / "ok.json").uuid != u1
    # review: the session DB still changes after this round wrapped (continued interactively) → old quota verdict void, ACTIVE (⛔ sleep / resume on a stale error)
    now = time.time()
    old = _run_out(tmp_path / "old.json", QUOTA_STDOUT, QUOTA_STDERR, started=now - 600, rc=3)
    assert AD.session_state(db, old).state == Q.ACTIVE


def test_outcome_for_one_shot_runs():
    # Red if: ask's single-round verdict is wrong: rc=0 with answer not success / quota hit not recognised (no claude fallback) / status failed with a response counted success
    st, ans = AD.outcome(OK_STDOUT, "", 0)
    assert st.state == Q.ENDED and ans == "done"
    st, ans = AD.outcome(QUOTA_STDOUT, QUOTA_STDERR, 3, started=1_800_000_000.0)
    assert st.state == Q.LIMITED and st.resets_at is not None and ans == ""
    bad = json.dumps({"conversation_id": CID, "status": "ERROR", "response": "half", "error": "x"})
    assert AD.outcome(bad, "", 1)[0].state == Q.TRANSIENT


# ---------------- pool agy slot ----------------

class Choice:
    def __init__(self, account="agy:google", env=None, key_sha=""):
        self.account, self._env, self.key_sha = account, env if env is not None else {"GEMINI_API_KEY": ""}, key_sha

    def full_env(self):
        return dict(self._env)


class Wait:
    def __init__(self, until, reasons=None):
        self.until, self.reasons = until, reasons or {"agy:google": "Gemini group used up"}


class Leg:
    def __init__(self):
        self.events = []

    def fallback(self, why, until, task=""):
        self.events.append(("fallback", until, task))

    def restored(self, detail, task=""):
        self.events.append(("restored", task))


def _step(p):
    """Test description of "this pool slot" → a pool flow ticket (Choice → login / key slot, Wait → no account at all)."""
    if isinstance(p, Choice):
        return AF.login_step() if p.account == "agy:google" else AF.key_step()
    if isinstance(p, Wait):
        return AF.wait_step(p.until, p.reasons)
    return p                                    # exception: raised when picking


def _auth(tmp_path, picks, now=1_800_000_000.0):
    """Fake pool (`tests/agyfake.py`): hands out picks in order (the last one forever); after a quota hit the pool cools that slot: a following Wait is its recovery time,
    otherwise no account at all for 9 hours (a real pool won't hand out a slot marked limited; after `AgySessionAuth.limited` there is no ticket and the pool is asked again)."""
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    seq = [_step(x) for x in picks]
    after = [x for x in seq[1:] if isinstance(x, AF.PF.Step) and x.kind == AF.PF.WAIT][:1] or [AF.wait_step(now + 9 * 3600)]
    pool = AF.FakePool(*seq, after_limit=after)
    ticket = pool.ticket(task=None)
    ticket.now = lambda: now
    a = AD.AgySessionAuth(ticket=ticket, leg=Leg(), now=lambda: now, task="bl-x")
    a.fake_pool = pool
    return a, pool.reports


def test_session_auth_pick_wait_limited_and_restore(tmp_path):
    # Red if: a slot is still given on pool Wait (would only hit quota) / Wait's recovery time lost (relay can't tell how long to sleep, dispatch can't decide a leg switch) /
    #           quota hit not reported to the pool, no fallback ledger / success doesn't record restored / pool errors bypass the pool / local cooldown kept again
    now = 1_800_000_000.0
    a, rep = _auth(tmp_path, [Wait(now + 7200)])
    assert a.pick() is None and a.next_free_at() == now + 7200 and "Gemini group used up" in a.wait_reason
    assert a.ticket.state == "wait"
    a, rep = _auth(tmp_path, [Choice(), Wait(now + 1800)])
    assert a.pick() == {"GEMINI_API_KEY": ""} and a.account == "agy:google" and a.next_free_at() == now
    a.limited(now + 3600, "hit quota")
    assert rep == [("agy:google", "limited")] and a.leg.events[0][:2] == ("fallback", now + 3600)
    # the recovery time is re-asked from the pool after a quota hit (another slot works in 30 minutes), ⛔ pinned to the exhausted slot's 1 hour (review round 2)
    assert a.next_free_at() == now + 1800 and a.account == ""
    a, rep = _auth(tmp_path / "2", [Choice()])
    a.pick()
    a.succeeded()
    assert rep == [("agy:google", "ok")] and a.leg.events == [("restored", "bl-x")]
    a, _ = _auth(tmp_path / "3", [RuntimeError("pool unreachable")])
    assert a.pick() is None and "account pool unavailable" in a.wait_reason and a.ticket.state == "down"
    assert a.next_free_at() == now + 300                                  # pool unreachable: ask again in 5 minutes, ⛔ guessing a slot locally


def test_ready_needs_binary_and_grant(tmp_path):
    # Red if: "usable" reported with no agy installed / on pool Wait (auto picks agy and can't start); the precheck records a pick event
    seen = []

    def factory(picks):
        def make():
            a, _ = _auth(tmp_path, picks)
            seen.append(a)
            return a
        return make
    assert AD.ready(str(tmp_path / "no-agy"))[0] is False
    exe = tmp_path / "agy"
    exe.write_text("")
    ok, why = AD.ready(str(exe), auth_factory=factory([Wait(1_800_003_600.0)]))
    assert not ok and "Gemini group used up" in why
    assert AD.ready(str(exe), auth_factory=factory([Choice()])) == (True, "")


# ---------------- engine choice: dispatch works without claude ----------------

def test_auto_never_needs_claude_when_agy_or_codex_ready():
    # Red if (claude may be unavailable any time after the Claude-first window, engine_prefs.toml): auto still touches Claude when agy / codex work; picks one this item already exhausted
    def boom():
        raise AssertionError("must not be asked")
    c = DE.choose("auto", ops=False, agy_ready=lambda: (True, ""), codex_ready=boom, claude_has_account=False, now=AFTER_END)
    assert c.engine == DE.AGY
    c = DE.choose("auto", ops=False, agy_ready=boom, codex_ready=lambda: (True, ""), skip=frozenset({DE.AGY}), now=AFTER_END)
    assert c.engine == DE.CODEX and "agy already hit its quota on this item" in c.why
    c = DE.choose("auto", ops=False, agy_ready=boom, codex_ready=boom, skip=frozenset({DE.AGY, DE.CODEX}), now=AFTER_END)
    assert c.engine == DE.CLAUDE
    assert DE.requested("agy") == DE.AGY and DE.ENGINES == (DE.AGY, DE.CODEX, DE.CLAUDE)


# ---------------- relay watching agy sessions ----------------

def test_relay_resumes_agy_with_conversation_and_switches_leg(tmp_path, monkeypatch, _agy_home):
    # Red if: relay resumes agy with claude --resume / no --conversation / the pool slot's env (key removed) not applied / quota hit under
    #           auto still sleeps 9 hours (no leg switch via dispatch) / with agy requested, switches instead of sleeping
    wt = tmp_path / "wt"
    _hooks(wt)
    sid = "rs-agy"
    (_agy_home / "conversations" / f"{CID}.db").write_bytes(b"x")
    seen = {}

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        seen.update(argv=argv, env=env, cwd=cwd)
        out_path.write_text(json.dumps({"type": "gideon.run_started", "at": time.time()}) + "\n" + OK_STDOUT + "\n")
        return 0
    monkeypatch.setattr(CXD, "run_round", fake_round)
    a, rep = _auth(tmp_path, [Choice()], now=time.time())
    s = AD.AgySession(worktree=wt, agent="gideon-dev", sdir=R.session_dir(sid), conversation_id=CID, auth=a)
    rl = R.Relay(session_id=sid, cwd=wt, config_dir=tmp_path, codex=s, auth=a, sleep=lambda x: None,
                 extra_env={"GEMINI_API_KEY": "leak"})
    assert rl.engine == "agy"
    assert rl.resume("t") == 0
    assert seen["argv"][1:3] == ["--conversation", CID] and "relay done --session rs-agy" in seen["argv"][-1]
    assert "GEMINI_API_KEY" not in seen["env"] and seen["env"]["GIDEON_AGY_HEADLESS"] == "1"
    assert rl.state_of(rl.session_file()).state == Q.ENDED
    # quota hit (recovers in 9 hours): auto (leg_switch_s>0) → dispatch switches legs; pool records limited
    assert a.pick() is not None                      # the last round's ticket closed ok; before this round ask the pool for a new one (as a real relay resume does)
    _run_out(R.session_dir(sid) / "run-002.json", QUOTA_STDOUT, QUOTA_STDERR, started=time.time(), rc=3)
    rl.leg_switch_s = D.LEG_SWITCH_S
    rl.sleep = lambda x: pytest.fail("auto must not sleep waiting for agy quota")
    why = rl.step()
    assert why and why.startswith(R.LEG) and ("agy:google", "limited") in rep
    # agy requested (leg_switch_s=0): sleep until reset then resume as before, ⛔ switch legs
    slept, t = [], [datetime.now(timezone.utc)]

    def nap(x):
        slept.append(x)
        t[0] = t[0] + timedelta(seconds=x)
    rl2 = R.Relay(session_id=sid, cwd=wt, config_dir=tmp_path, codex=s, auth=None, sleep=nap, clock=lambda: t[0])
    monkeypatch.setattr(rl2, "_resume_and_check", lambda reason, uuid: "done: x")
    assert rl2.step() == "done: x" and sum(slept) > 9 * 3600


def test_relay_status_and_stop_know_agy(tmp_path, monkeypatch):
    # Red if: relay status looks up an agy session as a Claude session file (not found) / stop kills relay only, not agy and its tool children
    sid = "rs-st"
    sd = R.session_dir(sid)
    sd.mkdir(parents=True)
    (sd / "config.json").write_text(json.dumps({"engine": "agy", "cwd": str(tmp_path), "config_dir": str(tmp_path),
                                                 "agent": "gideon-dev", "pid": 1, "pgid": 1}))
    (sd / AD.SESSION_FILE).write_text(json.dumps({"conversation_id": CID}))
    _run_out(sd / "run-000.json", QUOTA_STDOUT, QUOTA_STDERR, rc=3)
    st = R.status(sid)
    assert st["engine"] == "agy" and st["agy_conversation"] == CID and st["session_state"]["state"] == Q.LIMITED
    assert "agy" in R.TREE_ENGINES


# ---------------- dispatch end to end ----------------

def fake_agy(tmp_path: Path) -> str:
    """Fake agy: records argv / env / credential; creates the session .db; FAKE_AGY_MODE=quota → the quota error measured on 1.5.30, rc 3 (quota_nodb:
    no session DB; block_then_quota: first set the backlog item blocked), else set it done, write the relay wrap-up marker, return success."""
    exe = tmp_path / "fake-agy"
    exe.write_text(r"""#!/usr/bin/env python3
import hashlib, json, os, pathlib, sys
argv = sys.argv[1:]
cid = argv[argv.index("--conversation") + 1] if "--conversation" in argv else "00000000-0000-4000-8000-0000000000a8"
tok = os.environ.get("GIDEON_DEV_CRED", "")
cred = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "devcreds" / (hashlib.sha256(tok.encode()).hexdigest() + ".json")
rec = json.loads(cred.read_text()) if tok and cred.exists() else {}
with open(os.environ["FAKE_AGY_CALLS"], "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "cred": rec, "headless": os.environ.get("GIDEON_AGY_HEADLESS"),
                        "outer": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"), "key": os.environ.get("GEMINI_API_KEY"),
                        "dispatch_env": os.environ.get("GIDEON_DISPATCH_SESSION")}) + "\n")
mode = os.environ.get("FAKE_AGY_MODE", "")
if mode != "quota_nodb":                     # quota_nodb: refused at the first model call, not even a session DB
    db = pathlib.Path(os.environ["GIDEON_AGY_HOME"]) / "conversations" / (cid + ".db")
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"sqlite")
if mode == "block_then_quota":               # the session wrote backlog block before hitting quota
    p = pathlib.Path(os.getcwd()) / os.environ["FAKE_ITEM_FILE"]
    t = p.read_text()
    for old in ("open", "doing"):
        t = t.replace('status = "%s"' % old, 'status = "blocked"')
    p.write_text(t)
if mode in ("quota", "quota_nodb", "block_then_quota"):
    err = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 9h42m31s."
    print(json.dumps({"conversation_id": cid, "status": "ERROR", "response": "", "error": err, "finished_reason": "error"}))
    sys.stderr.write("error: " + err + "\nAGY_ERROR: " + json.dumps({"status": "RESOURCE_EXHAUSTED", "error_code": 429}) + "\n")
    sys.exit(3)
p = pathlib.Path(os.getcwd()) / os.environ["FAKE_ITEM_FILE"]
s = p.read_text()
for old in ("open", "doing"):
    s = s.replace('status = "%s"' % old, 'status = "done"')
s = s.replace('evidence = ""', 'evidence = "tests/test_x.py green;实测:a fake agy session ran in the worktree;知识: 无新知识 — a fake session in a test fixture has nothing to record"')
p.write_text(s)
sd = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "relay" / os.environ["GIDEON_DISPATCH_SESSION"]
sd.mkdir(parents=True, exist_ok=True)
(sd / "done").write_text("fake\n")
print(json.dumps({"conversation_id": cid, "status": "SUCCESS", "response": "done", "finished_reason": "stop"}))
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


class FakeAgyAuth:
    """Stand-in for the pool agy slot: `grant=False` = pool Wait (recovers in 9 hours)."""

    def __init__(self, task="", grant=True):
        self.task, self.grant, self.calls = task, grant, []
        self.account, self._fp, self.wait_reason = "", "", ""
        self.until = None
        self.last_env = None

    def pick(self):
        self.calls.append("pick")
        if not self.grant or self.until:
            self.account, self.wait_reason = "", "pool Wait: agy:google Gemini group used up"
            return None
        self.account = "agy:google"
        self.last_env = {"GEMINI_API_KEY": ""}
        return dict(self.last_env)

    def materialize(self):
        pass

    def after_run(self):
        pass

    def limited(self, until, reason=""):
        self.calls.append("limited")
        self.until = until

    def auth_failed(self):
        self.calls.append("auth_failed")

    def succeeded(self):
        self.calls.append("succeeded")

    def next_free_at(self):
        if self.until:
            return self.until
        return time.time() if self.grant else time.time() + 9 * 3600

    def now(self):
        return time.time()


def _calls(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_dispatch_agy_engine_end_to_end(env, tmp_path, monkeypatch):
    # Red if: agy requested yet claude starts / -p not last / no --agent (hook can't identify the dev session) / outer agy session id or key leaks into the child /
    #           no headless flag / no dev credential (engine=agy) / session id not saved (resume can't attach) / prompt doesn't say how agy records receipts /
    #           history and logs don't show which provider
    calls = tmp_path / "agy-calls.jsonl"
    monkeypatch.setenv("FAKE_AGY_CALLS", str(calls))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "outer-conv")
    monkeypatch.setenv("GEMINI_API_KEY", "paid-key")
    it = env.bl.add("build a small feature with agy", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    monkeypatch.setattr(D.Dispatcher, "_agy_worktree_problem", lambda self, cwd: "")   # the fake worktree has no .agents/hooks.json
    auths = []
    d = env.dispatcher(FakeGit(), engine=DE.AGY, agy_bin=fake_agy(tmp_path), agy_tier=lambda: ("claude-opus-5-5-high", "high"),
                       agy_auth_factory=lambda task: auths.append(FakeAgyAuth(task)) or auths[-1])
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.AGY and "[agy]" in out.line(), out
    assert env.calls() == []                                            # claude not started
    [call] = _calls(calls)
    argv, wt = call["argv"], D.worktree_dir(it.id)
    assert argv[-2] == "-p" and it.id in argv[-1] and "ANTIGRAVITY_CONVERSATION_ID" in argv[-1]
    assert argv[argv.index("--agent") + 1] == "gideon-dev" and "--effort" not in argv
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5-high" and "--dangerously-skip-permissions" in argv
    assert call["cwd"] == str(wt) and call["headless"] == "1" and call["outer"] is None and call["key"] is None
    assert call["cred"]["engine"] == DE.AGY and call["cred"]["expert"] == "gideon-dev" and call["dispatch_env"] == SID
    assert not any(DC.cred_dir().glob("*.json"))                        # credential deleted when the session ends
    assert json.loads((R.session_dir(SID) / AD.SESSION_FILE).read_text())["conversation_id"] == CID
    assert auths and auths[0].task == it.id and "pick" in auths[0].calls
    # review: the first round uses the slot wait_for_account picked (⛔ pick again); success reports ok to the pool / Leg.restored
    assert auths[0].calls.count("pick") == 1 and "succeeded" in auths[0].calls
    hist = json.loads((D.state_dir() / "history.jsonl").read_text().splitlines()[-1])
    assert hist["engine"] == DE.AGY
    choice = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines() if '"engine_choice"' in x][-1]
    assert choice["engine"] == DE.AGY and choice["why"] == "agy requested explicitly"


def _auto(env, tmp_path, monkeypatch, auths, *, sids, clock=lambda: AFTER_DT):
    monkeypatch.setattr(D.Dispatcher, "_agy_worktree_problem", lambda self, cwd: "")
    monkeypatch.setattr(D.Dispatcher, "_codex_worktree_problem", lambda self, cwd: "")
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (True, ""))
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    monkeypatch.setenv("FAKE_CODEX_CALLS", str(tmp_path / "codex-calls.jsonl"))
    return env.dispatcher(FakeGit(), engine=DE.AUTO, sids=sids, agy_bin=fake_agy(tmp_path), agy_tier=lambda: ("m-high", ""),
                          agy_auth_factory=lambda task: auths[-1], codex_bin=fake_codex(tmp_path),
                          codex_tier=lambda: ("gpt-6.2-sol", "high"), codex_auth_factory=FakeAuth, clock=clock)


def test_dispatch_auto_agy_quota_mid_session_switches_to_codex(env, tmp_path, monkeypatch):
    # Red if (wiring contract): agy quota hit (recovers in 9 hours) under auto still sleeps / goes to a human — the same item should continue on codex;
    #           limited not reported to the pool; handover prompt doesn't say to check the worktree first; the switched-away agy is picked again
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    monkeypatch.setenv("FAKE_AGY_MODE", "quota")
    it = env.bl.add("agy hits quota, switch to codex", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    auths = [FakeAgyAuth()]
    sid2 = "eeeeeeee-0000-1111-2222-333333333333"
    d = _auto(env, tmp_path, monkeypatch, auths, sids=[SID, sid2])
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.CODEX, out
    assert "limited" in auths[0].calls and len(_calls(tmp_path / "agy-calls.jsonl")) == 1
    [cx] = _calls(tmp_path / "codex-calls.jsonl")
    assert "Relay" in cx["prompt"] and "agy" in cx["prompt"]
    hist = [json.loads(x) for x in (D.state_dir() / "history.jsonl").read_text().splitlines()]
    assert [(h["result"], h["engine"]) for h in hist[-2:]] == [(D.LEG, DE.AGY), (D.VERIFIED, DE.CODEX)]
    ev = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines()]
    leg = [e for e in ev if e.get("event") == "leg_switch"]
    assert leg and leg[-1]["skip"] == [DE.AGY]
    last_choice = [e for e in ev if e.get("event") == "engine_choice"][-1]
    assert last_choice["engine"] == DE.CODEX and last_choice["skipped"] == [DE.AGY]


def test_dispatch_auto_agy_no_grant_at_start_switches_without_spawning(env, tmp_path, monkeypatch):
    # Red if: precheck passed but the pool says Wait (9 hours) at start — auto sleeps 9 hours holding the lock / starts agy and hits quota; should go to codex directly
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    it = env.bl.add("no agy slot at start", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    auths = [FakeAgyAuth(grant=False)]
    d = _auto(env, tmp_path, monkeypatch, auths, sids=[SID, "eeeeeeee-0000-1111-2222-333333333333"])
    d.relay_factory = lambda **k: R.Relay(sleep=lambda s: pytest.fail("must not sleep waiting for agy"), **k)
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.CODEX, out
    assert _calls(tmp_path / "agy-calls.jsonl") == []


def test_needs_claude_with_agy(env, monkeypatch):
    # Red if: with all Claude accounts cooling (month-end retire) auto / agy-requested items sleep for Claude; an ops item blocks the queue head though agy works (bl-4d1d385f)
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (True, ""))
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (False, "x"))
    d = env.dispatcher(FakeGit(), engine=DE.AUTO)
    feat, ops = env.bl.add("write code", auto=True), env.bl.add("investigate", auto=True, kind="ops", expert="gideon-ha")
    # review: ops items start agy at the repo root; without .agents/hooks.json there _session falls back to claude → precheck must also wait for a Claude account
    assert d.needs_claude(ops) is True
    (d.root / ".agents").mkdir(parents=True, exist_ok=True)
    _hooks(d.root)
    assert d.needs_claude(feat) is False and d.needs_claude(ops) is False
    d.engine = DE.CODEX                       # ops item with codex requested: choose goes agy → claude: if agy works, don't wait for Claude
    assert d.needs_claude(ops) is False
    d.engine = DE.AUTO
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (False, "Wait"))
    assert d.needs_claude(feat) is True and d.needs_claude(ops) is True
    d.engine = DE.AGY
    assert d.needs_claude(feat) is False and d.needs_claude(ops) is False


# ---------------- hooks: agy domain-expert sessions started by dispatch ----------------

def test_agy_domain_dev_identity_needs_matching_agy_cred(tmp_path, monkeypatch):
    # Red if: an agy domain-expert session (agy-issued id, doesn't match DEV_ENV) isn't recognised as a dev session (can't edit its own code);
    #           or an interactive agy --agent <expert> without a credential is; or a credential whose expert differs from --agent passes
    root = _linked(tmp_path / "wt")
    orig = DC.identity
    monkeypatch.setattr(DC, "identity", lambda env=None, root_=None, now=None: orig(env, root=root, now=now))
    spec = _specialist()
    data = {"session_id": CID, "agent_type": spec, "_agy_native": True}
    monkeypatch.delenv(DC.CRED_ENV, raising=False)
    assert hooks.dev_expert_of(data) is None
    tok = DC.issue(item="bl-t", expert=spec, worktree=root, engine="agy", session="rs", ttl_s=600)
    monkeypatch.setenv(DC.CRED_ENV, tok)
    assert hooks.dev_expert_of(data) == spec
    assert hooks.dev_expert_of({**data, "_agy_native": False}) is None           # not from an agy hook: unchanged
    other = DC.issue(item="bl-t", expert="gideon-ha" if spec != "gideon-ha" else "gideon-nas", worktree=root,
                     engine="agy", session="rs", ttl_s=600)
    monkeypatch.setenv(DC.CRED_ENV, other)
    assert hooks.dev_expert_of(data) is None
    cx = DC.issue(item="bl-t", expert=spec, worktree=root, engine="codex", session="rs", ttl_s=600)
    monkeypatch.setenv(DC.CRED_ENV, cx)
    assert hooks.dev_expert_of(data) is None                                     # a codex credential doesn't vouch for an agy session
    # review: the engine=agy credential is in the agy tool child's env; claude -p / codex it starts (no --agent) ⛔ borrow it to pose as a dev session
    mine = DC.issue(item="bl-t", expert=spec, worktree=root, engine="agy", session="rs", ttl_s=600)
    monkeypatch.setenv(DC.CRED_ENV, mine)
    assert hooks.dev_expert_of({"session_id": "nested"}) is None and hooks._dev_cred({"session_id": "x"}) is None
    # review: with a broken registry (no expert recognisable) an agy dev session ⛔ gets main-session treatment: gideon-dev is always one, domain experts → UNKNOWN_EXPERT
    from gideon.dev import devmode as DM
    monkeypatch.setattr(hooks, "_expert_ids", lambda: set())
    assert hooks.dev_expert_of(data) == DM.UNKNOWN_EXPERT
    dev = DC.issue(item="bl-t", expert="gideon-dev", worktree=root, engine="agy", session="rs", ttl_s=600)
    monkeypatch.setenv(DC.CRED_ENV, dev)
    assert hooks.dev_expert_of({**data, "agent_type": "gideon-dev"}) == "gideon-dev"


# ---------------- ask ----------------

def _ask(tmp_path, monkeypatch, *, run, engine, auth=None, tools="", now=lambda: AFTER_END):
    exe = tmp_path / "agy"
    exe.write_text("")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    claude_calls = []
    monkeypatch.setattr(A, "_ask_claude", lambda expert, task, **k: claude_calls.append(task) or A.AskResult(
        True, expert, k["ask_id"], text="claude answer", detail="account=claude"))
    r = A.ask("gideon-ha", "check HA", run=run, engine=engine, agy_auth=auth, agy_tier=lambda: ("m-high", ""),
              new_id=lambda: "aid", tools=tools, now=now)
    return r, claude_calls


def test_ask_agy_success_and_auto_fallbacks(tmp_path, monkeypatch):
    # Red if: ask --engine agy doesn't start agy / wrong argv; under auto no claude fallback on agy pool Wait / quota hit (no answer),
    #           quota hit not reported to the pool; agy failed for another reason yet claude reruns it (possible repeated side effects); agy used when tools are restricted (can't be made read-only)
    seen = []

    def ok_run(argv, **kw):
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, OK_STDOUT, "")
    a, rep = _auth(tmp_path, [Choice()], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, run=ok_run, engine=DE.AGY, auth=a)
    assert r.ok and r.text == "done" and cl == [] and "engine=agy" in r.detail and rep == [("agy:google", "ok")]
    argv, kw = seen[0]
    assert argv[argv.index("--agent") + 1] == "gideon-ha" and argv[-2] == "-p" and "check HA" in argv[-1]
    assert kw["env"]["GIDEON_AGY_HEADLESS"] == "1" and "GEMINI_API_KEY" not in kw["env"]
    # auto + pool Wait → claude, reason in detail
    w, _ = _auth(tmp_path / "w", [Wait(time.time() + 3600)], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, run=lambda *x, **k: pytest.fail("agy must not start"), engine=DE.AUTO, auth=w)
    assert r.ok and cl and "agy not used" in r.detail and "Gemini group used up" in r.detail
    # agy requested + Wait → no fallback
    r, cl = _ask(tmp_path, monkeypatch, run=lambda *x, **k: pytest.fail("agy must not start"), engine=DE.AGY, auth=w)
    assert not r.ok and cl == []
    # auto + quota hit → report limited, fall back to claude
    q, rep = _auth(tmp_path / "q", [Choice()], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, engine=DE.AUTO, auth=q,
                 run=lambda argv, **k: subprocess.CompletedProcess(argv, 3, QUOTA_STDOUT, QUOTA_STDERR))
    assert r.ok and cl and rep == [("agy:google", "limited")] and "hit its quota" in r.detail
    # auto + agy failed otherwise → claude not rerun
    f, _ = _auth(tmp_path / "f", [Choice()], now=time.time())
    tr = json.dumps({"conversation_id": CID, "status": "ERROR", "error": "tool crashed"})
    r, cl = _ask(tmp_path, monkeypatch, engine=DE.AUTO, auth=f,
                 run=lambda argv, **k: subprocess.CompletedProcess(argv, 1, tr, ""))
    assert not r.ok and cl == [] and "engine=agy" in r.detail
    # auto + timeout → outcome unknown, no rerun
    def slow(argv, **k):
        raise subprocess.TimeoutExpired(argv, 1)
    t, _ = _auth(tmp_path / "t", [Choice()], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, engine=DE.AUTO, auth=t, run=slow)
    assert not r.ok and cl == [] and "outcome unknown" in r.detail
    # restricted tool set → claude directly
    r, cl = _ask(tmp_path, monkeypatch, engine=DE.AUTO, auth=a, tools="Read,Grep",
                 run=lambda *x, **k: pytest.fail("agy must not start"))
    assert r.ok and cl and "restricted tool set" in r.detail


# ---------------- only agy's model group (Claude / GPT) used up → switch to gemini ----------------

GROUP_ERR = ("Third-party quota reached. Please switch to Gemini models to continue, or wait for your quota to reset. "
             "Resets in 82h10m1s.")
GROUP_STDOUT = json.dumps({"conversation_id": CID, "status": "ERROR", "response": "", "error": GROUP_ERR,
                           "num_turns": 1, "finished_reason": "error"})
GROUP_STDERR = "error: " + GROUP_ERR + "\nAGY_ERROR: " + json.dumps({"status": "RESOURCE_EXHAUSTED", "error_code": 429})


def test_model_group_quota_switches_to_gemini_not_leg(tmp_path, monkeypatch, _agy_home):
    # Red if: agy's "Third-party quota … switch to Gemini" (real wording) treated as the whole slot exhausted → pool cools it for days,
    #           auto switches to codex (the Gemini group works); resume without the new --model / not persisted (next round hits claude again);
    #           already on gemini and hit again → endless switching (should be a normal quota hit)
    st, _ = AD.outcome(GROUP_STDOUT, GROUP_STDERR, 3, started=1_800_000_000.0)
    assert st.state == Q.LIMITED and st.limit_type == AD.MODEL_GROUP
    assert AD.outcome(QUOTA_STDOUT, QUOTA_STDERR, 3)[0].limit_type == "agy"
    # session: switch once, persist, no further switch
    wt = tmp_path / "wt"
    _hooks(wt)
    sid = "rs-grp"
    (_agy_home / "conversations" / f"{CID}.db").write_bytes(b"x")
    s = AD.AgySession(worktree=wt, agent="gideon-dev", model="claude-opus-5-5-high", sdir=R.session_dir(sid),
                      conversation_id=CID, fallback_model="gemini-4-neon-high")
    assert s.switch_model() and s.model == "gemini-4-neon-high" and not s.switch_model()
    s2 = AD.AgySession(worktree=wt, agent="gideon-dev", model="claude-opus-5-5-high", sdir=R.session_dir(sid),
                       fallback_model="gemini-4-neon-high")
    s2.load()
    assert s2.model == "gemini-4-neon-high" and s2.conversation_id == CID
    # relay: model group used up → switch to gemini and continue at once (same --conversation), ⛔ pool limited / leg switch / sleep
    seen = []

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        seen.append(argv)
        out_path.write_text(json.dumps({"type": "gideon.run_started", "at": time.time()}) + "\n" + OK_STDOUT + "\n")
        return 0
    monkeypatch.setattr(CXD, "run_round", fake_round)
    a, rep = _auth(tmp_path, [Choice(), Choice()], now=time.time())
    s3 = AD.AgySession(worktree=wt, agent="gideon-dev", model="claude-opus-5-5-high", sdir=R.session_dir("rs-grp2"),
                       conversation_id=CID, auth=a, fallback_model="gemini-4-neon-high")
    rl = R.Relay(session_id="rs-grp2", cwd=wt, config_dir=tmp_path, codex=s3, auth=a,
                 sleep=lambda x: pytest.fail("must not sleep when a model group is used up"), leg_switch_s=D.LEG_SWITCH_S)
    R.session_dir("rs-grp2").mkdir(parents=True, exist_ok=True)
    _run_out(R.session_dir("rs-grp2") / "run-000.json", GROUP_STDOUT, GROUP_STDERR, started=time.time(), rc=3)
    why = rl.step()
    assert not (why or "").startswith(R.LEG) and seen
    argv = seen[-1]
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-high" and argv[1:3] == ["--conversation", CID]
    assert ("agy:google", "limited") not in rep
    # already gemini and hit again → normal quota: auto hands to dispatch for a leg switch
    assert a.pick() is not None                      # last round's ticket closed; ask for a new one before this round
    _run_out(R.session_dir("rs-grp2") / "run-009.json", GROUP_STDOUT, GROUP_STDERR, started=time.time(), rc=3)
    why = rl.step()
    assert why and why.startswith(R.LEG) and ("agy:google", "limited") in rep


def test_ask_model_group_quota_retries_with_gemini(tmp_path, monkeypatch):
    # Red if: ask falls back to claude on a model-group limit (claude may be gone later) / re-asks without a new --model / cools the pool slot
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 3, GROUP_STDOUT, GROUP_STDERR)
        return subprocess.CompletedProcess(argv, 0, OK_STDOUT, "")
    a, rep = _auth(tmp_path, [Choice()], now=time.time())
    exe = tmp_path / "agy"
    exe.write_text("")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    monkeypatch.setattr(A, "_ask_claude", lambda *x, **k: pytest.fail("must not fall back to claude"))
    r = A.ask("gideon-ha", "check HA", run=run, engine=DE.AUTO, agy_auth=a, agy_tier=lambda: ("claude-opus-5-5-high", ""),
              agy_fallback="gemini-4-neon-high", new_id=lambda: "aid", now=lambda: AFTER_END)
    assert r.ok and len(calls) == 2 and rep == [("agy:google", "ok")]
    assert calls[0][calls[0].index("--model") + 1] == "claude-opus-5-5-high"
    assert calls[1][calls[1].index("--model") + 1] == "gemini-4-neon-high"


# ---------------- added in review round 1 ----------------

class NoCodex(FakeAuth):
    """All Codex accounts cooling (9 hours)."""

    def pick(self):
        self.calls.append("pick")
        return None

    def next_free_at(self):
        return time.time() + 9 * 3600


def test_dispatch_auto_codex_no_account_at_start_goes_to_claude(env, tmp_path, monkeypatch):
    # Red if: under auto, no agy slot → codex, which also has none → recorded "session did not start" for selfheal / sleeps 9 hours holding the lock, ⛔ continue to claude
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    it = env.bl.add("neither agy nor codex has a slot", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    d = _auto(env, tmp_path, monkeypatch, [FakeAgyAuth(grant=False)],
              sids=[SID, "eeeeeeee-0000-1111-2222-333333333333", "ffffffff-0000-1111-2222-333333333333"])
    d.codex_auth_factory = NoCodex
    d.relay_factory = lambda **k: R.Relay(sleep=lambda s: None if s <= R.POLL_SEC else pytest.fail(f"slept {s}s"), **k)
    [out] = d.run(it.id)
    assert out.engine == DE.CLAUDE and out.result == D.VERIFIED, out
    assert _calls(tmp_path / "agy-calls.jsonl") == [] and env.calls()


def test_leg_switch_keeps_heal_instructions(env, monkeypatch):
    # Red if: the post-selfheal round switches legs on quota and the handover prompt overwrites the selfheal instruction (what to fix) → the next engine doesn't know
    it = env.bl.add("leg switch after self-heal", auto=True)
    d = env.dispatcher(FakeGit(), engine=DE.AUTO)
    seen, outs = [], [D.Outcome(it.id, D.UNVERIFIED, "x", engine=DE.AGY), D.Outcome(it.id, D.LEG, "q", engine=DE.AGY),
                      D.Outcome(it.id, D.VERIFIED, engine=DE.CODEX)]
    monkeypatch.setattr(d, "_session", lambda it_, agent, **k: seen.append(k["extra"]) or outs[len(seen) - 1])
    monkeypatch.setattr(d, "_heal", lambda it_, out, wt: "fix HEAL-X")
    monkeypatch.setattr(D, "park", lambda out, seen=None: None)
    assert d._dispatch(it, "gideon-dev", wt=None, ops=False).result == D.VERIFIED
    assert seen[1] == "fix HEAL-X" and "fix HEAL-X" in seen[2] and "Relay" in seen[2]


def test_relay_auto_no_account_switches_leg_not_blocked(tmp_path):
    # Red if: under auto a pool error / no recovery time (next_free_at=None) makes relay write BLOCKED, while the first round in the same case switches legs
    class Broken(FakeAgyAuth):
        def next_free_at(self):
            return None
    s = AD.AgySession(worktree=tmp_path, agent="gideon-dev", sdir=R.session_dir("rs-nb"), conversation_id=CID)
    rl = R.Relay(session_id="rs-nb", cwd=tmp_path, config_dir=tmp_path, codex=s, auth=Broken(grant=False),
                 sleep=lambda x: pytest.fail("must not sleep"), leg_switch_s=D.LEG_SWITCH_S)
    assert rl._resume_and_check("x", "").startswith(R.LEG)
    assert R.marker(rl.sdir) is None


def test_ask_agy_guards_from_review(tmp_path, monkeypatch):
    # Red if: agy already did work (num_turns>1) before the quota hit yet switches model / reruns on claude (repeated side effects); the outer dispatch's dev credential
    #           passed into a consult session (hook takes ask for a dev session); skip-permissions start where cwd has no agy hooks
    monkeypatch.setenv(DC.CRED_ENV, "outer-token")
    worked = json.dumps({"conversation_id": CID, "status": "ERROR", "response": "", "error": GROUP_ERR,
                         "num_turns": 4, "finished_reason": "error"})
    calls = []

    def run(argv, **kw):
        calls.append(kw["env"])
        return subprocess.CompletedProcess(argv, 3, worked, GROUP_STDERR)
    a, rep = _auth(tmp_path, [Choice()], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, run=run, engine=DE.AUTO, auth=a)
    assert not r.ok and cl == [] and len(calls) == 1 and DC.CRED_ENV not in calls[0]
    assert AD.did_work(worked) and not AD.did_work(GROUP_STDOUT) and AD.did_work("{}")
    # directory without hooks → no agy, auto falls back to claude
    bare = tmp_path / "bare"
    bare.mkdir()
    exe = tmp_path / "agy"
    monkeypatch.setattr(A, "_ask_claude", lambda expert, task, **k: A.AskResult(True, expert, k["ask_id"], text="c"))
    r = A.ask("gideon-ha", "check", run=lambda *x, **k: pytest.fail("agy must not start"), engine=DE.AUTO, agy_auth=a,
              agy_tier=lambda: ("m", ""), new_id=lambda: "aid2", cwd=bare, now=lambda: AFTER_END)
    assert r.ok and "hooks.json" in r.detail and exe.exists()


# ---------------- CLI ----------------

def test_cli_engine_flags(tmp_path, monkeypatch):
    # Red if: dispatch / relay / ask CLIs lack agy (can't name it) / relay start in background drops --engine /
    #           relay --engine agy doesn't accept ANTIGRAVITY_CONVERSATION_ID / watched target not switched to the agy session
    from gideon.dev import cli as DCLI
    ap = DCLI.build_parser()
    assert ap.parse_args(["dispatch", "run", "bl-x", "--engine", "agy"]).engine == "agy"
    assert ap.parse_args(["ask", "gideon-ha", "--task-file", "f", "--engine", "agy"]).engine == "agy"
    spawned = []
    monkeypatch.setattr(R, "spawn_detached", lambda argv, log: spawned.append(argv) or 1)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CID)
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    with pytest.raises(SystemExit):        # review: no agy hooks in the dir (.agents/hooks.json) → ⛔ resume with skip-permissions
        DCLI._relay_from_args(ap.parse_args(["relay", "run", "--engine", "agy", "--cwd", str(tmp_path)]))
    (tmp_path / ".agents").mkdir()
    _hooks(tmp_path)
    assert DCLI.main(["relay", "start", "--engine", "agy", "--agent", "gideon-dev", "--cwd", str(tmp_path),
                      "--no-notify"]) == 0
    argv = spawned[0]
    assert argv[argv.index("--session") + 1] == CID and argv[argv.index("--engine") + 1] == "agy"
    a = ap.parse_args(["relay", "run", "--engine", "agy", "--cwd", str(tmp_path), "--agent", "gideon-dev"])
    rl = DCLI._relay_from_args(a)
    assert rl.engine == "agy" and rl.session_id == CID and rl.codex.conversation_id == CID
    a = ap.parse_args(["relay", "run", "--cwd", str(tmp_path)])
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    with pytest.raises(SystemExit):                                     # a Claude watcher ⛔ takes an agy session id
        DCLI._relay_from_args(a)


# ---------------- added in review round 2 ----------------

def _hooks_variant(d: Path, mutate) -> Path:
    cfg = json.loads(REAL_HOOKS)
    mutate(cfg)
    (d / ".agents").mkdir(parents=True, exist_ok=True)
    (d / ".agents" / "hooks.json").write_text(json.dumps(cfg), encoding="utf-8")
    return d


def test_hooks_problem_checks_content_not_just_file(tmp_path):
    # Red if: hooks.json present but empty / bad JSON / whole group disabled / PreToolUse without agy-pre / blocks only some tools, and passes →
    #           agy started with --dangerously-skip-permissions has no write or command gate
    assert "no .agents/hooks.json" in AD.hooks_problem(tmp_path)
    assert AD.hooks_problem(_hooks(tmp_path / "ok")) == ""
    (tmp_path / "e" / ".agents").mkdir(parents=True)
    for text in ("{}", "not json", "[]"):
        (tmp_path / "e" / ".agents" / "hooks.json").write_text(text)
        assert AD.hooks_problem(tmp_path / "e"), text

    def disable(c):
        c["gideon"]["enabled"] = False

    def narrow(c):
        c["gideon"]["PreToolUse"][0]["matcher"] = "run_command"

    def other(c):
        c["gideon"]["PreToolUse"][0]["hooks"][0]["command"] = "true"

    def drop(c):
        del c["gideon"]["PreToolUse"]
    for i, m in enumerate((disable, narrow, other, drop)):
        assert "agy-pre" in AD.hooks_problem(_hooks_variant(tmp_path / f"v{i}", m)), m.__name__


def test_relay_rechecks_agy_hooks_before_each_resume(tmp_path, monkeypatch):
    # Red if: hooks disabled / removed between rounds and relay still resumes with --dangerously-skip-permissions (no gate)
    wt = _hooks(tmp_path / "wt")
    monkeypatch.setattr(CXD, "run_round", lambda *a, **k: pytest.fail("gate gone, must not resume"))
    s = AD.AgySession(worktree=wt, agent="gideon-dev", sdir=R.session_dir("rs-hk"), conversation_id=CID)
    rl = R.Relay(session_id="rs-hk", cwd=wt, config_dir=tmp_path, codex=s, sleep=lambda x: None)
    _hooks_variant(wt, lambda c: c["gideon"].update(enabled=False))
    assert rl.resume("t") == -1
    kind, text = R.marker(rl.sdir)
    assert kind == R.BLOCKED and "gate recheck" in text


def test_run_round_scrubs_key_on_disk_and_is_private(tmp_path, monkeypatch):
    # Red if: an API key echoed by a key slot stays in run-NNN.json (only the status summary masked) / file readable by others with default perms
    key = "AIza" + "Q" * 35

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        with out_path.open("w", encoding="utf-8") as f:
            f.write(f"error: API key not valid: {key}\n")
        return 1
    monkeypatch.setattr(CXD, "run_round", fake_round)
    out = tmp_path / "sd" / "run-001.json"
    AD.AgySession(worktree=tmp_path, agent="gideon-dev").run_round(["agy"], "", {}, tmp_path, out, 10)
    text = out.read_text(encoding="utf-8")
    assert key not in text and "<打码>" in text and AD.RUN_ENDED in text
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_run_tree_kills_tool_children_on_timeout(tmp_path):
    # Red if: ask's agy timeout kills only agy, its tool children (file writes / ops commands) keep running after the reported timeout
    import psutil
    pidf = tmp_path / "pid"
    with pytest.raises(subprocess.TimeoutExpired):
        AD.run_tree(["sh", "-c", f"sleep 60 >/dev/null 2>&1 & echo $! > {pidf}; wait"], timeout=1)
    pid = int(pidf.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild still alive")
    assert AD.run_tree(["sh", "-c", "echo hi; echo err >&2"], timeout=10).stdout == "hi\n"


def test_ask_default_run_kills_tree_and_model_group_after_work_not_cooled(tmp_path, monkeypatch):
    # Red if: ask uses default subprocess.run (no descendant kill on timeout); agy already called tools before the Claude/GPT group limit yet the whole slot is cooled
    #           (without a readable /usage the gemini group is blocked too)
    used = []

    def tree(argv, **kw):
        used.append(argv)
        out = json.dumps({**json.loads(GROUP_STDOUT), "num_turns": 4})
        return subprocess.CompletedProcess(argv, 3, out, GROUP_STDERR)
    monkeypatch.setattr(AD, "run_tree", tree)
    a, rep = _auth(tmp_path, [Choice()], now=time.time())
    r, cl = _ask(tmp_path, monkeypatch, run=A.default_run, engine=DE.AUTO, auth=a)
    assert used and not r.ok and cl == [] and ("agy:google", "limited") not in rep


def test_session_state_review2_edges(tmp_path, _agy_home):
    # Red if: rc 0 with no output counts as ENDED (pool records ok); a different run_ended time each round keeps the "no progress" fingerprint changing;
    #           activity only in brain/<session id> after the round (continued elsewhere) not recognised; auth wording only in stderr treated as transient
    empty = _run_out(tmp_path / "e.json", rc=0)
    assert AD.session_state(None, empty).state != Q.ENDED
    db = _agy_home / "conversations" / f"{CID}.db"
    db.write_bytes(b"x")
    old = time.time() - 600
    os.utime(db, (old, old))
    a = _run_out(tmp_path / "a.json", QUOTA_STDOUT, started=old - 10, rc=3)
    b = _run_out(tmp_path / "b.json", QUOTA_STDOUT, started=old - 5, rc=3)
    assert AD.session_state(db, a).uuid == AD.session_state(db, b).uuid
    assert AD.session_state(db, a).state == Q.LIMITED
    brain = _agy_home / "brain" / CID
    brain.mkdir(parents=True)
    (brain / "step.pb").write_bytes(b"y")              # brain still active 10 minutes after wrap-up
    assert AD.session_state(db, a, home=_agy_home).state == Q.ACTIVE
    st, _ = AD.outcome(json.dumps({"status": "ERROR", "response": "", "error": ""}), "Error: not logged in", 1)
    assert st.state == Q.AUTH


def test_relay_restart_does_not_overwrite_older_rounds(tmp_path, monkeypatch):
    # Red if: after restarting the watcher rounds count from 0, the next round overwrites run-001 while latest_run still picks the old run-007
    wt = _hooks(tmp_path / "wt")
    sd = R.session_dir("rs-rs")
    sd.mkdir(parents=True)
    for n in (0, 1, 7):
        _run_out(sd / f"run-{n:03d}.json", QUOTA_STDOUT, rc=3)
    seen = []

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        seen.append(out_path.name)
        out_path.write_text(OK_STDOUT + "\n")
        return 0
    monkeypatch.setattr(CXD, "run_round", fake_round)
    s = AD.AgySession(worktree=wt, agent="gideon-dev", sdir=sd, conversation_id=CID)
    rl = R.Relay(session_id="rs-rs", cwd=wt, config_dir=tmp_path, codex=s, sleep=lambda x: None)
    rl.resume("t")
    assert seen == ["run-008.json"] and R.latest_run(sd).name == "run-008.json"


def test_dispatch_and_manual_relay_cannot_both_watch_one_agy_conversation(tmp_path):
    # Red if: dispatch's watcher locks by dispatch uuid and manual relay --engine agy by agy session id, both resume one agy session
    wt = _hooks(tmp_path / "wt")
    a = R.Relay(session_id="rs-disp", cwd=wt, config_dir=tmp_path,
                codex=AD.AgySession(worktree=wt, agent="gideon-dev", sdir=R.session_dir("rs-disp"), conversation_id=CID))
    b = R.Relay(session_id=CID, cwd=wt, config_dir=tmp_path,
                codex=AD.AgySession(worktree=wt, agent="gideon-dev", sdir=R.session_dir(CID), conversation_id=CID))
    with a.guard() as got_a:
        assert got_a
        with b.guard() as got_b:
            assert not got_b
    with b.guard() as got_b:                  # obtainable once the first releases
        assert got_b


def test_leg_rc_is_not_a_signal_exit_code():
    # Red if: LEG_RC falls in -1…-64 (return code of a signal-killed child, -5 = SIGTRAP) — a real crash taken for "no slot on round one" and switches legs
    assert not -64 <= D.LEG_RC <= -1


def test_dispatch_leg_after_block_does_not_hand_to_next_engine(env, tmp_path, monkeypatch):
    # Red if: the previous engine wrote backlog block before the quota hit and _drive switches without verifying — the next redoes from the full start prompt / ignores block
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    monkeypatch.setenv("FAKE_AGY_MODE", "block_then_quota")
    it = env.bl.add("block first, then hit quota", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    d = _auto(env, tmp_path, monkeypatch, [FakeAgyAuth()], sids=[SID, "eeeeeeee-0000-1111-2222-333333333333"])
    d.heal = False
    [out] = d.run(it.id)
    assert out.result != D.VERIFIED and out.engine == DE.AGY, out
    assert not (tmp_path / "codex-calls.jsonl").exists()
    assert "verification before engine switch" in out.detail


def test_dispatch_agy_first_run_quota_without_db_switches_leg(env, tmp_path, monkeypatch):
    # Red if: agy hits quota on its first call with no session DB → recorded "session did not start" for selfheal, neither pool limited nor leg switch
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    monkeypatch.setenv("FAKE_AGY_MODE", "quota_nodb")
    it = env.bl.add("quota on first round with no session DB", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    auths = [FakeAgyAuth()]
    d = _auto(env, tmp_path, monkeypatch, auths, sids=[SID, "eeeeeeee-0000-1111-2222-333333333333"])
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.CODEX, out
    assert "limited" in auths[0].calls


def test_session_worktree_without_agy_hooks_falls_to_codex_not_claude(env, monkeypatch):
    # Red if: old worktree has no agy hooks but codex works, _session falls straight back to claude (needs_claude judged by codex and didn't wait for Claude)
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (True, ""))
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    monkeypatch.setattr(D.Dispatcher, "_agy_worktree_problem", lambda self, cwd: "no agy hooks")
    monkeypatch.setattr(D.Dispatcher, "_codex_worktree_problem", lambda self, cwd: "")
    d = env.dispatcher(FakeGit(), engine=DE.AUTO, sids=[SID, "eeeeeeee-0000-1111-2222-333333333333"],
                       codex_auth_factory=FakeAuth, clock=lambda: AFTER_DT)
    picked = []
    monkeypatch.setattr(D.Dispatcher, "_drive", lambda self, it, rl, wt, **k: picked.append(rl.engine) or
                        D.Outcome(it.id, D.UNVERIFIED, "x"))
    monkeypatch.setattr(D.Dispatcher, "codex_tier", lambda self: ("gpt-6.2-sol", "high"), raising=False)
    it = env.bl.add("old worktree", auto=True)
    d._session(it, D.AGENT, wt=None, ops=False)
    assert picked == [DE.CODEX]
    monkeypatch.setattr(D.Dispatcher, "_codex_worktree_problem", lambda self, cwd: "codex hooks incomplete")
    d._session(it, D.AGENT, wt=None, ops=False)
    assert picked[-1] == DE.CLAUDE


# ---------------- added before review round 3 ----------------

def test_hooks_command_must_run_the_gate_not_mention_it(tmp_path):
    # Red if: a hook command that only mentions gideon-dev hook agy-pre (echo / more commands after) passes
    for i, cmd in enumerate(("echo gideon-dev hook agy-pre", "/x/bin/gideon-dev hook agy-pre; true",
                             "true || bin/gideon-dev hook agy-pre")):
        d = _hooks_variant(tmp_path / f"c{i}", lambda c: c["gideon"]["PreToolUse"][0]["hooks"][0].update(command=cmd))
        assert AD.hooks_problem(d), cmd


def test_run_tree_kills_orphaned_tool_holding_the_pipe(tmp_path):
    # Red if: agy exited first and an orphaned tool process holds the output pipe — killing agy's descendants misses it and communicate waits forever
    import psutil
    pidf = tmp_path / "pid"
    t0 = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        AD.run_tree(["sh", "-c", f"(sleep 60 & echo $! > {pidf}); sleep 60"], timeout=1)
    assert time.time() - t0 < 20
    pid = int(pidf.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.1)
    else:
        pytest.fail("orphan tool process still alive")


def test_ask_scrubs_key_echoed_in_answer(tmp_path, monkeypatch):
    # Red if: the key slot's key is in the tool env and an answer echoing it is written / printed as is
    key = "AIza" + "K" * 35
    out = json.dumps({"conversation_id": CID, "status": "SUCCESS", "response": f"env has {key}", "finished_reason": "stop"})
    a, _ = _auth(tmp_path, [Choice()], now=time.time())
    r, _ = _ask(tmp_path, monkeypatch, run=lambda argv, **k: subprocess.CompletedProcess(argv, 0, out, ""),
                engine=DE.AGY, auth=a)
    assert r.ok and key not in r.text and key not in r.path.read_text(encoding="utf-8")


def test_ops_session_never_leg_switches(env, monkeypatch):
    # Red if: an ops item (may have run write capabilities) switches legs on quota under auto; the new session lacks the previous request_id / readback, repeating side effects
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (True, ""))
    monkeypatch.setattr(D.Dispatcher, "_agy_worktree_problem", lambda self, cwd: "")
    d = env.dispatcher(FakeGit(), engine=DE.AUTO, agy_auth_factory=lambda task: FakeAgyAuth(task))
    seen = []
    monkeypatch.setattr(D.Dispatcher, "_drive", lambda self, it, rl, wt, **k: seen.append(rl.leg_switch_s) or
                        D.Outcome(it.id, D.UNVERIFIED, "x"))
    ops = env.bl.add("investigate", auto=True, kind="ops", expert="gideon-ha")
    d._session(ops, "gideon-ha", wt=None, ops=True)
    assert seen == [0.0]


def test_leg_outcome_keeps_unrepairable_problems(env, monkeypatch):
    # Red if: verification found an out-of-scope landing (unrepairable) yet hands to the next engine because the item is still doing
    it = env.bl.add("quota after an out-of-scope landing", auto=True)
    d = env.dispatcher(FakeGit(), engine=DE.AUTO)
    monkeypatch.setattr(d, "verify", lambda iid, wt, ops=False: D.Verdict(D.UNVERIFIED, "out of scope", [D.Problem(D.NO_OWNER, "x")]))
    rl = R.Relay(session_id="rs-lo", cwd=d.root, config_dir=d.root)
    out = d._leg_outcome(it, rl, None, False, "hit quota")
    assert out.result != D.LEG and d._last_kinds == (D.NO_OWNER,)
    monkeypatch.setattr(d, "verify", lambda iid, wt, ops=False: D.Verdict(D.UNVERIFIED, "not finished", [D.Problem(D.NOT_DONE, "x")]))
    assert d._leg_outcome(it, rl, None, False, "hit quota").result == D.LEG


def test_agy_sigill_does_not_touch_codex_binary(tmp_path):
    # Red if: agy resume killed by SIGILL and relay runs the Codex-only binary self-heal (wrongly changes the local codex version)
    s = AD.AgySession(worktree=tmp_path, agent="gideon-dev", sdir=R.session_dir("rs-ill"), conversation_id=CID)
    rl = R.Relay(session_id="rs-ill", cwd=tmp_path, config_dir=tmp_path, codex=s,
                 heal_binary=lambda: pytest.fail("codex must not be touched"))
    assert rl.binary_fault(132) is False and rl.binary_fault(-4) is False and rl.fault is None


def test_capture_only_reads_this_rounds_log(tmp_path):
    # Red if: no session id read this round, old logs searched and the previous round's (pre model switch) id written into agy.json
    sd = tmp_path / "sd"
    sd.mkdir()
    (sd / "agy-run-000.log").write_text(f"Created conversation {CID}\n")
    (sd / "agy-run-001.log").write_text("nothing here\n")
    s = AD.AgySession(worktree=tmp_path, agent="gideon-dev", sdir=sd)
    assert s.capture(_run_out(tmp_path / "r.json", rc=1)) == ""
    (sd / "agy-run-002.log").write_text(f"Created conversation {CID2}\n")
    assert s.capture(_run_out(tmp_path / "r2.json", rc=1)) == CID2


def test_first_run_rechecks_hooks_after_waiting_for_grant(env, tmp_path, monkeypatch):
    # Red if: gate fine at dispatch but hooks removed / disabled while waiting for a slot, and round one still starts with --dangerously-skip-permissions
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    it = env.bl.add("gate vanishes while waiting", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    state = {"bad": ""}
    monkeypatch.setattr(D.Dispatcher, "_agy_worktree_problem", lambda self, cwd: state["bad"])

    class Grab(FakeAgyAuth):
        def pick(self):
            state["bad"] = "hooks deleted"
            return super().pick()
    d = env.dispatcher(FakeGit(), engine=DE.AGY, agy_bin=fake_agy(tmp_path), agy_tier=lambda: ("m-high", ""),
                       agy_auth_factory=lambda task: Grab(task))
    d.heal = False
    [out] = d.run(it.id)
    assert out.result != D.VERIFIED and _calls(tmp_path / "agy-calls.jsonl") == []


# ---------------- bl-7c481571: Claude first before month end, back to agy → codex after MONTH_END ----------------

def test_devengine_month_end_claude_first_then_agy_codex_only_alex_sam(monkeypatch, tmp_path):
    # Red if (bl-7c481571): before month end auto doesn't try claude first / Claude unusable without agy→codex / still claude past MONTH_END /
    #           falls back to retired claude past MONTH_END / main codex not filtered at MONTH_END (only codex_a, codex_b)
    st = pool_says(monkeypatch)                      # inside the window the pool still accepts Claude and main Codex

    def ok():
        return True, ""

    def no(why):
        return lambda: (False, why)

    def boom():
        raise AssertionError("later engines must not be asked")

    # inside the Claude-first window: auto = claude → agy → codex, ops = claude → agy
    assert DE.order_for(ops=False, now=BEFORE_END) == (DE.CLAUDE, DE.AGY, DE.CODEX)
    assert DE.order_for(ops=True, now=BEFORE_END) == (DE.CLAUDE, DE.AGY)
    assert DE.choose("auto", ops=False, claude_ready=ok, agy_ready=boom, codex_ready=boom, now=BEFORE_END).engine == DE.CLAUDE
    c = DE.choose("auto", ops=False, claude_ready=no("all cooling"), agy_ready=ok, codex_ready=boom, now=BEFORE_END)
    assert c.engine == DE.AGY and "all cooling" in c.why
    c = DE.choose("auto", ops=False, claude_has_account=False, agy_ready=no("Wait"), codex_ready=ok, now=BEFORE_END)
    assert c.engine == DE.CODEX and "Wait" in c.why
    assert DE.choose("auto", ops=False, claude_ready=boom, agy_ready=ok, codex_ready=boom,
                     skip=frozenset({DE.CLAUDE}), now=BEFORE_END).engine == DE.AGY
    assert DE.choose("auto", ops=False, claude_ready=boom, agy_ready=boom, codex_ready=ok,
                     skip=frozenset({DE.CLAUDE, DE.AGY}), now=BEFORE_END).engine == DE.CODEX
    assert DE.choose("auto", ops=True, claude_ready=ok, agy_ready=boom, now=BEFORE_END).engine == DE.CLAUDE
    assert DE.choose("auto", ops=True, claude_ready=no("cooling"), agy_ready=ok, now=BEFORE_END).engine == DE.AGY
    assert DE.can_leg_switch(DE.CLAUDE, ops=False, now=BEFORE_END) is True
    assert DE.can_leg_switch(DE.AGY, ops=False, skip=frozenset({DE.CLAUDE}), now=BEFORE_END) is True
    assert DE.can_leg_switch(DE.CODEX, ops=False, skip=frozenset({DE.CLAUDE, DE.AGY}), now=BEFORE_END) is False

    st.update(claude_gone=True, codex_main_gone=True)   # after the window the pool retired Claude and main Codex (scheduled via registry_set_retire)
    # after the retirement: back to agy → codex (codex_a / codex_b only), never fall back to retired claude
    assert DE.order_for(ops=False, now=AFTER_END) == (DE.AGY, DE.CODEX, DE.CLAUDE)
    assert DE.order_for(ops=True, now=AFTER_END) == (DE.AGY, DE.CLAUDE)
    assert DE.choose("auto", ops=False, claude_ready=boom, agy_ready=ok, codex_ready=boom, now=AFTER_END).engine == DE.AGY
    assert DE.choose("auto", ops=False, claude_ready=boom, agy_ready=no("Wait"), codex_ready=ok, now=AFTER_END).engine == DE.CODEX
    assert DE.choose("auto", ops=False, agy_ready=no("Wait"), codex_ready=no("cooling"), now=AFTER_END).engine == DE.CODEX
    assert DE.choose("auto", ops=True, agy_ready=no("Wait"), now=AFTER_END).engine == DE.AGY
    assert DE.can_leg_switch(DE.AGY, ops=False, now=AFTER_END) is True
    assert DE.can_leg_switch(DE.CODEX, ops=False, skip=frozenset({DE.AGY}), now=AFTER_END) is False
    # with the main account retired codex gives only codex_a / codex_b (the pool decides retirement, Gideon keeps no list)
    from tests.poolcodexfake import FakeCodexPool
    pool = FakeCodexPool(tmp_path, names=("codex_a", "codex_b"), tokens=("k", "t"))
    cauth = CXD.CodexSessionAuth(tmp_path / "cxh", now=lambda: AFTER_END, pick_fn=pool.pick, report_fn=pool.report)
    assert cauth.pick() is not None and cauth.account == "codex_a" and "codex" not in {n for n in pool.names}


def test_dispatch_before_month_end_prefers_claude_and_leg_switches_to_agy_then_codex(env, tmp_path, monkeypatch):
    # Red if (bl-7c481571): before month end dispatch auto doesn't pick claude / no agy→codex without leg_switch_s on a Claude rate limit (or no slot on round one)
    monkeypatch.setenv("FAKE_AGY_CALLS", str(tmp_path / "agy-calls.jsonl"))
    it = env.bl.add("claude first before month end", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    d = _auto(env, tmp_path, monkeypatch, [FakeAgyAuth()], sids=[SID], clock=lambda: BEFORE_DT)
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.CLAUDE and env.calls() and _calls(tmp_path / "agy-calls.jsonl") == []
    ev = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines() if '"engine_choice"' in x]
    assert ev[-1]["engine"] == DE.CLAUDE

    # no Claude slot on round one (9 hours) → auto doesn't sleep, switches to agy; agy hits quota → codex finishes
    class CoolingClaude:
        account = ""
        wait_reason = "Claude cooling"

        def __init__(self):
            self.calls = 0

        def check(self, *, keep=False):
            self.calls += 1
            return self.calls <= 2                # a slot at precheck, just taken at real start (tests the first-round leg switch)

        def pick(self):
            return None

        def next_free_at(self):
            return time.time() + 9 * 3600

        def now(self):
            return time.time()

        def release(self):
            return True

    monkeypatch.setenv("FAKE_AGY_MODE", "quota")
    it2 = env.bl.add("Claude hits quota, switch to agy then codex", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it2))
    d2 = _auto(env, tmp_path, monkeypatch, [FakeAgyAuth()],
               sids=[SID, "eeeeeeee-0000-1111-2222-333333333333", "ffffffff-0000-1111-2222-333333333333"],
               clock=lambda: BEFORE_DT)
    d2.auth = CoolingClaude()
    d2.relay_factory = lambda **k: R.Relay(sleep=lambda s: None if s <= R.POLL_SEC else pytest.fail(f"slept {s}s"), **k)
    [out2] = d2.run(it2.id)
    assert out2.result == D.VERIFIED and out2.engine == DE.CODEX, out2
    hist = [json.loads(x) for x in (D.state_dir() / "history.jsonl").read_text().splitlines()]
    assert [(h["result"], h["engine"]) for h in hist[-3:]] == [(D.LEG, DE.CLAUDE), (D.LEG, DE.AGY), (D.VERIFIED, DE.CODEX)]


def test_ask_auto_before_month_end_prefers_claude_and_falls_to_agy_only_before_work(tmp_path, monkeypatch):
    # Red if (bl-7c481571): before month end ask auto doesn't use claude first / no agy fallback when Claude fails before working / agy rerun after Claude did work
    exe = tmp_path / "agy"
    exe.write_text("")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    agy_calls = []

    def ok_agy(argv, **kw):
        agy_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, OK_STDOUT, "")

    a, _ = _auth(tmp_path, [Choice()], now=BEFORE_END)
    # Claude succeeds → agy untouched
    monkeypatch.setattr(A, "_ask_claude", lambda expert, task, **k: A.AskResult(
        True, expert, k["ask_id"], text="claude answer", detail="account=claude"))
    r = A.ask("gideon-ha", "look up HA", run=lambda *x, **k: pytest.fail("agy must not start"), engine=DE.AUTO,
              agy_auth=a, agy_tier=lambda: ("m-high", ""), new_id=lambda: "a1", now=lambda: BEFORE_END)
    assert r.ok and r.text == "claude answer"
    # Claude fails before doing work (before_work=True) → fall back to agy
    monkeypatch.setattr(A, "_ask_claude", lambda expert, task, **k: A.AskResult(
        False, expert, k["ask_id"], detail="claude_all: rate limited", before_work=True))
    r2 = A.ask("gideon-ha", "look up HA", run=ok_agy, engine=DE.AUTO, agy_auth=a, agy_tier=lambda: ("m-high", ""),
               new_id=lambda: "a2", now=lambda: BEFORE_END)
    assert r2.ok and r2.text == "done" and "claude not used" in r2.detail and len(agy_calls) == 1
    # Claude fails after doing work (before_work=False) → never rerun on agy
    monkeypatch.setattr(A, "_ask_claude", lambda expert, task, **k: A.AskResult(
        False, expert, k["ask_id"], detail="timeout, outcome unknown", before_work=False))
    r3 = A.ask("gideon-ha", "look up HA", run=lambda *x, **k: pytest.fail("agy must not rerun after work was done"), engine=DE.AUTO,
               agy_auth=a, agy_tier=lambda: ("m-high", ""), new_id=lambda: "a3", now=lambda: BEFORE_END)
    assert not r3.ok and "timeout" in r3.detail


def test_review1_fixes_claude_ask_spawn_retire_and_dispatch_edges(env, tmp_path, monkeypatch, fakepool):
    # Red if (bl-7c481571 dev-review round 1, 1 high + 5 medium; since bl-e00f1bf3 the pool decides "retired"):
    # 1) _ask_claude still marks before_work=True on a rate limit after the process started → auto reruns a writable task on agy;
    # 2) on retry the pool has retired Claude but a new session starts on the retired account;
    # 3) claude executable missing inside the Claude-first window and auto still picks claude instead of agy/codex;
    # 4) pool says Claude retired, needs_claude still True for an ops item (blocks the queue head) / _session still forces retired Claude when hooks are missing;
    # 5) a short reset (5 minutes) in Claude's first-round rate-limit banner is ignored and legs switch early.
    fp, st = fakepool, pool_says(monkeypatch)
    fake_cl = tmp_path / "fake-cl"
    fake_cl.write_text("")
    monkeypatch.setenv("CLAUDE_BIN", str(fake_cl))
    clock = [BEFORE_END]
    fp.now = lambda: clock[0]
    calls = []

    def run_cross(argv, **kw):
        calls.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        clock[0] = AFTER_END                                        # after the first rate limit the pool retires all of Claude
        st["claude_gone"] = True
        fp.retired.update(fp.tokens)
        return subprocess.CompletedProcess(argv, 1, "You've hit your session limit · resets 3pm (UTC)", "")

    res = A.ask("gideon-ha", "look up HA", run=run_cross, now=lambda: clock[0], engine=DE.AUTO, agy_bin=str(tmp_path / "agy"),
                agy_auth=FakeAgyAuth(), agy_tier=lambda: ("m", ""), new_id=lambda: "r1")
    # 1) auto writable task, first account hits a limit after the process started: no account switch, no agy rerun (before_work=False)
    assert not res.ok and len(calls) == 1 and not res.before_work
    # 2) a path that may switch accounts (claude explicitly): the pool retired Claude after round one → no ticket, no second session on a retired account
    clock[0], calls[:] = BEFORE_END, []
    st["claude_gone"] = False
    fp.retired.clear()
    res_cl = A.ask("gideon-ha", "look up HA", run=run_cross, now=lambda: clock[0], engine=DE.CLAUDE, new_id=lambda: "r1b")
    assert not res_cl.ok and len(calls) == 1 and "no usable Claude account" in res_cl.detail and not fp.tickets
    st["claude_gone"] = False
    fp.retired.clear()

    # 3) before month end claude_bin not found → auto switches to agy
    d_miss = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: BEFORE_DT)
    d_miss.claude_bin = str(tmp_path / "no-such-claude")
    monkeypatch.setattr(d_miss, "agy_ready", lambda: (True, ""))
    c_miss = d_miss.pick_engine(ops=False)
    assert c_miss.engine == DE.AGY and "not found" in c_miss.why

    # 4) pool says Claude retired: needs_claude must be False for an ops item when agy is unusable (no queue-head block); _session with missing hooks goes BLOCKED, no Claude
    st["claude_gone"] = True
    d_after = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: AFTER_DT)
    monkeypatch.setattr(d_after, "agy_ready", lambda: (False, "Wait"))
    monkeypatch.setattr(d_after, "codex_ready", lambda: (False, "Wait"))
    ops = env.bl.add("investigate", auto=True, kind="ops", expert="gideon-ha")
    assert d_after.needs_claude(ops) is False
    monkeypatch.setattr(d_after, "_agy_worktree_problem", lambda cwd: "no agy hooks")
    out_ops = d_after._session(ops, "gideon-ha", wt=None, ops=True)
    assert out_ops.result == D.BLOCKED and "Claude is retired" in out_ops.detail and env.calls() == []

    st["claude_gone"] = False
    # 5) Claude's first-round banner says reset in 5 minutes (≤ 20) → _first_run_fault parses the real until, sets stay_engine + wait_until
    t_now = [datetime(2026, 12, 13, 14, 55, tzinfo=timezone.utc)]
    slept = []

    def advance(s):
        slept.append(s)
        t_now[0] = t_now[0] + timedelta(seconds=s)

    d_lim = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: t_now[0], sleep=advance)
    rl = R.Relay(session_id="r1-lim", cwd=d_lim.root, config_dir=d_lim.root, sleep=lambda s: None)
    rl.leg_switch_s = D.LEG_SWITCH_S
    rl.sdir.mkdir(parents=True, exist_ok=True)
    (rl.sdir / "run-000.json").write_text(json.dumps({"is_error": True, "result": "You've hit your session limit · resets 3pm (UTC)"}))
    monkeypatch.setattr(d_lim, "_first_run", lambda rl_, prompt, cwd: 1)
    it_lim = env.bl.add("short rate limit keeps the engine", auto=True)
    out_lim = d_lim._drive(it_lim, rl, wt=None, ops=False)
    assert out_lim.result == D.UNVERIFIED and rl.fault.get("stay_engine") is True
    assert rl.fault["until"] == datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc).timestamp()
    got = d_lim._account_fault(it_lim, D.Outcome(it_lim.id, D.UNVERIFIED, "x", fault=rl.fault), None, False, 1)
    assert got is not None and it_lim.id not in d_lim._avoid and sum(slept) == 300.0

    # 6) a non-executable claude_bin isn't usable; Claude doesn't enable leg_switch_s without a following executable or hooks; agy requested with missing hooks doesn't stick on Claude after month end
    non_exec = tmp_path / "non-exec-claude"
    non_exec.write_text("#!/bin/sh\n")
    d_nx = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: BEFORE_DT)
    d_nx.claude_bin = str(non_exec)
    monkeypatch.setattr(d_nx, "agy_ready", lambda: (True, ""))
    assert d_nx.pick_engine(False).engine == DE.AGY
    d_hk = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: BEFORE_DT,
                          agy_bin=str(tmp_path / "no-agy"), codex_bin=str(tmp_path / "no-codex"))
    assert d_hk._has_switchable_next(DE.CLAUDE, d_hk.root, frozenset()) is False
    st["claude_gone"] = True
    d_after_agy = env.dispatcher(FakeGit(), engine=DE.AGY, clock=lambda: AFTER_DT)
    monkeypatch.setattr(d_after_agy, "_agy_worktree_problem", lambda cwd: "agy hooks missing")
    assert d_after_agy.needs_claude(ops) is False


def test_review2_fixes_decode_error_skip_loop_avoid_bin_last_kinds_and_waitable(env, tmp_path, monkeypatch, fakepool):
    # Red if (bl-7c481571 dev-review round 2, 1 high + 5 medium):
    # 1) a UnicodeDecodeError decoding _ask_claude output counts as not started and auto reruns a writable task on agy;
    # 2) before month end with Claude in skip and the worktree lacking agy/codex hooks, _session forces the skipped Claude back;
    # 3) re-picking with avoid=agy still selects Claude without its executable (ignoring a usable Codex);
    # 4) _session returns BLOCKED early without clearing _last_kinds, reusing the previous item's out-of-scope verdict;
    # 5) after Claude is retired, agy only briefly cooling and codex missing its binary → choose wrongly picks the binary-less codex.
    fakepool.now, st = (lambda: BEFORE_END), pool_says(monkeypatch)
    fake_cl = tmp_path / "fake-cl2"
    fake_cl.write_text("")
    monkeypatch.setenv("CLAUDE_BIN", str(fake_cl))

    attempts = []

    def boom_decode(argv, **kw):
        attempts.append(1)
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    r = A.ask("gideon-ha", "look up HA", run=boom_decode,
              now=lambda: BEFORE_END, engine=DE.AUTO, agy_bin=str(tmp_path / "agy"),
              agy_auth=FakeAgyAuth(), agy_tier=lambda: ("m", ""), new_id=lambda: "r2")
    assert not r.ok and attempts == [1] and not r.before_work

    # 2) Claude already in skip and the worktree lacks agy/codex hooks → BLOCKED, Claude not re-selected, stale _last_kinds cleared
    d = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: BEFORE_DT)
    d._last_kinds = (D.NO_OWNER,)
    monkeypatch.setattr(d, "agy_ready", lambda: (True, ""))
    monkeypatch.setattr(d, "codex_ready", lambda: (True, ""))
    monkeypatch.setattr(d, "_agy_worktree_problem", lambda cwd: "agy hooks missing")
    monkeypatch.setattr(d, "_codex_worktree_problem", lambda cwd: "codex hooks missing")
    it = env.bl.add("missing hooks don't return to a skipped engine", auto=True)
    out = d._session(it, D.AGENT, wt=None, ops=False, skip=frozenset({DE.CLAUDE}))
    assert out.result == D.BLOCKED and "already skipped" in out.detail and d._last_kinds == () and env.calls() == []

    # 3) avoid=agy, Claude binary missing, Codex usable → Codex (not the binary-less Claude)
    d_av = env.dispatcher(FakeGit(), engine=DE.AUTO, clock=lambda: BEFORE_DT)
    d_av.claude_bin = str(tmp_path / "missing-claude")
    monkeypatch.setattr(d_av, "_pick_engine", lambda ops, skip=frozenset(): DE.Choice(DE.AGY, "agy"))
    monkeypatch.setattr(d_av, "codex_ready", lambda: (True, ""))
    assert d_av.pick_engine(False, avoid=DE.AGY).engine == DE.CODEX

    st["claude_gone"] = True
    # 5) Claude retired, agy only Wait (recoverable), codex binary missing or no account in the source of truth (hard unavailable) → give agy and sleep
    c = DE.choose("auto", ops=False, agy_ready=lambda: (False, "agy unusable now (pool Wait)"),
                  codex_ready=lambda: (False, "cannot find codex"), now=AFTER_END)
    assert c.engine == DE.AGY
    c2 = DE.choose("auto", ops=False, agy_ready=lambda: (False, "agy unusable now (pool Wait)"),
                   codex_ready=lambda: (False, "no usable Codex account in the source of truth"), now=AFTER_END)
    assert c2.engine == DE.AGY
