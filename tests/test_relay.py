# -*- coding: utf-8 -*-
"""Rate-limit relay: detection and the resume loop. Each test notes what change would turn it red."""
from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gideon.dev import quota as Q  # noqa: E402
from gideon.dev import relay as R  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 10, 17, 8, 0, tzinfo=timezone.utc)


def rec_user(uuid="u1", ts="2026-10-17T07:00:00Z"):
    return {"type": "user", "uuid": uuid, "timestamp": ts, "message": {"role": "user", "content": "hi"}}


def rec_end(uuid="a1", ts="2026-10-17T07:01:00Z"):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts,
            "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}


def rec_limit(uuid="L1", resets=None, text="You've hit your session limit · resets 6:10pm (America/Vancouver)"):
    r = {"type": "assistant", "uuid": uuid, "timestamp": "2026-10-17T07:02:00Z", "isApiErrorMessage": True,
         "error": "rate_limit", "apiErrorStatus": 429,
         "message": {"role": "assistant", "stop_reason": "stop_sequence", "content": [{"type": "text", "text": text}]}}
    if resets is not None:
        r["quotaLimits"] = {"status": "rejected", "resetsAt": resets, "rateLimitType": "five_hour"}
    return r


def write_session(cfg: Path, recs: list[dict]) -> Path:
    d = cfg / "projects" / "-tmp-x"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{SID}.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


# ---------- quota detection ----------

def test_structured_resets_at_wins_over_banner(tmp_path):
    # red if: priority flips to parsing the banner first (banner says 6:10pm local, the structured field says otherwise)
    ts = int((NOW + timedelta(hours=2)).timestamp())
    p = write_session(tmp_path, [rec_user(), rec_limit(resets=ts)])
    st = Q.session_state(p, now=NOW)
    assert st.state == Q.LIMITED
    assert st.resets_at == NOW + timedelta(hours=2)
    assert st.limit_type == "five_hour"


def test_banner_fallback_uses_banner_timezone():
    # red if: without structured fields, 6:10pm is read as UTC
    st = Q.classify_record(rec_limit(), now=NOW)
    assert st.state == Q.LIMITED
    # 2026-10-17 18:10 PDT == 2026-10-18 01:10 UTC
    assert st.resets_at == datetime(2026, 10, 18, 1, 10, tzinfo=timezone.utc)


def test_weekly_banner_with_date():
    st = Q.parse_banner_reset("You've hit your weekly limit · resets Oct 20 at 6am (America/Vancouver)", now=NOW)
    assert st == datetime(2026, 10, 20, 13, 0, tzinfo=timezone.utc)


def test_banner_text_quoted_in_body_is_not_a_limit(tmp_path):
    # red if: keywords are searched in the body (a session discussing limits is misread as limited)
    rec = rec_end(uuid="a9")
    rec["message"]["content"][0]["text"] = "Last time You've hit your session limit · resets 6pm was because..."
    p = write_session(tmp_path, [rec_user(), rec])
    assert Q.session_state(p, now=NOW).state == Q.ENDED


def test_tool_use_and_tool_result_are_active(tmp_path):
    tool = {"type": "assistant", "uuid": "a2", "timestamp": "2026-10-17T07:01:00Z",
            "message": {"stop_reason": "tool_use", "content": []}}
    assert Q.classify_record(tool).state == Q.ACTIVE
    assert Q.classify_record(rec_user()).state == Q.ACTIVE


def test_overload_is_transient_and_auth_is_auth():
    over = {"type": "assistant", "uuid": "e", "isApiErrorMessage": True, "apiErrorStatus": 529, "error": "unknown",
            "message": {"content": [{"type": "text", "text": "API Error: 529 Overloaded"}]}}
    assert Q.classify_record(over).state == Q.TRANSIENT
    auth = dict(over, apiErrorStatus=401, message={"content": [{"type": "text", "text": "Not logged in · Please run /login"}]})
    assert Q.classify_record(auth).state == Q.AUTH


def test_sidechain_and_meta_records_are_skipped(tmp_path):
    side = rec_limit(uuid="S")
    side["isSidechain"] = True
    p = write_session(tmp_path, [rec_end(), side, {"type": "system", "uuid": "sys"}])
    assert Q.session_state(p, now=NOW).state == Q.ENDED


# ---------- relay loop ----------

class Clock:
    def __init__(self, t):
        self.t = t
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += timedelta(seconds=s)


def fake_claude(tmp_path: Path, cfg: Path, script: str) -> str:
    """A fake claude: each call appends the records the script gives for that call number to the session file."""
    exe = tmp_path / "fake-claude"
    counter = tmp_path / "calls"
    exe.write_text(f"""#!/usr/bin/env python3
import json, sys, pathlib
c = pathlib.Path({str(counter)!r}); n = int(c.read_text()) if c.exists() else 0; c.write_text(str(n+1))
plan = {script}
sess = next(pathlib.Path({str(cfg)!r}).glob('projects/*/{SID}.jsonl'))
recs = plan[min(n, len(plan)-1)]
with sess.open('a') as f:
    for r in recs: f.write(json.dumps(r) + '\\n')
print(json.dumps({{"argv": sys.argv[1:]}}))
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def make_relay(tmp_path, cfg, claude_bin, clock, **kw):
    r = R.Relay(session_id=SID, cwd=tmp_path, config_dir=cfg, claude_bin=claude_bin, **kw)
    r.sleep, r.clock = clock.sleep, clock.now
    r.wallclock = lambda: clock.now().timestamp()
    return r


def test_waits_once_until_reset_then_resumes(tmp_path, state_dir):
    # red if: probes during the wait / resumes before the reset time / resume command lacks --resume <sid>
    cfg = tmp_path / "cfg"
    reset = NOW + timedelta(hours=3)
    write_session(cfg, [rec_user(), rec_limit(resets=int(reset.timestamp()))])
    done = [{"type": "assistant", "uuid": "a-after", "timestamp": "2026-10-17T11:00:00Z",
             "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "done"}]}}]
    exe = fake_claude(tmp_path, cfg, json.dumps([done]))
    clock = Clock(NOW)
    r = make_relay(tmp_path, cfg, exe, clock)
    assert r.step() is None
    calls = int((tmp_path / "calls").read_text())
    assert calls == 1
    assert clock.now() >= reset + timedelta(seconds=R.BUFFER_SEC)
    assert all(s <= R.MAX_SLEEP_CHUNK for s in clock.slept)   # chunked sleep: no oversleep after suspend
    out = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())
    assert out["argv"][:3] == ["-p", "--resume", SID]
    assert "--permission-mode" in out["argv"]


def test_yields_when_someone_else_resumes_during_wait(tmp_path, state_dir):
    # red if: someone resumed the session by hand while waiting and relay still resumes on time (two agents on one session)
    cfg = tmp_path / "cfg"
    p = write_session(cfg, [rec_user(), rec_limit(resets=int((NOW + timedelta(hours=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, "[[]]")
    clock = Clock(NOW)
    orig = clock.sleep

    def sleep_and_user_types(s):
        orig(s)
        with p.open("a") as f:
            f.write(json.dumps(rec_user(uuid="manual")) + "\n")
    clock.sleep = sleep_and_user_types
    r = make_relay(tmp_path, cfg, exe, clock)
    assert r.step() is None
    assert not (tmp_path / "calls").exists()


def test_repeated_limit_with_past_reset_backs_off(tmp_path, state_dir):
    # red if: after the reset time passed and limits hit again, it hammers immediately (6h cliff / blind retry)
    cfg = tmp_path / "cfg"
    past = int((NOW - timedelta(minutes=5)).timestamp())
    write_session(cfg, [rec_user(), rec_limit(uuid="L0", resets=past)])
    again = [[rec_limit(uuid=f"L{i}", resets=past)] for i in range(1, 5)]
    exe = fake_claude(tmp_path, cfg, json.dumps(again))
    clock = Clock(NOW)
    r = make_relay(tmp_path, cfg, exe, clock)
    t0 = clock.now()
    r.step()                       # first time: reset passed -> resume now
    assert int((tmp_path / "calls").read_text()) == 1
    assert (clock.now() - t0).total_seconds() < R.ELAPSED_BACKOFF_SEC[0]
    t1 = clock.now()
    r.step()                       # hit again -> back off at least 5 minutes
    assert (clock.now() - t1).total_seconds() >= R.ELAPSED_BACKOFF_SEC[0]
    t2 = clock.now()
    r.step()
    assert (clock.now() - t2).total_seconds() >= R.ELAPSED_BACKOFF_SEC[1]


def test_done_marker_stops(tmp_path, state_dir):
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW + timedelta(hours=1)).timestamp()))])
    R.write_marker(SID, R.DONE, "all good")
    r = make_relay(tmp_path, cfg, "/nonexistent", Clock(NOW))
    assert r.step().startswith("done")


def test_no_progress_three_times_blocks(tmp_path, state_dir):
    # red if: retries forever although the session never changes
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW - timedelta(minutes=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, "[[]]")      # fake claude writes nothing
    r = make_relay(tmp_path, cfg, exe, Clock(NOW))
    why = None
    for _ in range(10):
        why = r.step()
        if why:
            break
    assert why == "blocked: no progress"
    assert (state_dir / "relay" / SID / "blocked").exists()


def test_repeated_text_without_tool_progress_stops_dispatch_resume(tmp_path, state_dir):
    # Red if: every new reply has a new UUID but no tool call succeeded, yet it keeps continuing up to max_rounds.
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    exe = fake_claude(tmp_path, cfg, repr([[rec_end(f"a{i}")] for i in range(2, 6)]))
    r = make_relay(tmp_path, cfg, exe, Clock(NOW), extra_env={R.DISPATCH_ENV: SID})
    results = [r._resume_and_check("idle_ended_2min", f"a{i}") for i in range(1, 4)]
    assert results == [None, None, "blocked: no tool progress"]
    assert (tmp_path / "calls").read_text() == "3"


def test_codex_failed_tool_is_not_progress(tmp_path):
    # Red if: a failed Codex command, although it has a tool result, counts as progress.
    rollout = tmp_path / "rollout.jsonl"
    rollout.touch()
    before = R._transcript_position(rollout)
    payload = {"type": "function_call_output", "output": [{"type": "input_text", "text": "Process exited with code 2\n"}]}
    rollout.write_text(json.dumps({"type": "response_item", "payload": payload}) + "\n")
    assert R._tool_progress(rollout, before) is False
    payload["output"][0]["text"] = "Process exited with code 0\nOutput:\nPast log:\nProcess exited with code 2"
    rollout.write_text(json.dumps({"type": "response_item", "payload": payload}) + "\n")
    assert R._tool_progress(rollout, before) is True


def test_auth_failure_blocks_without_resume(tmp_path, state_dir):
    cfg = tmp_path / "cfg"
    auth = {"type": "assistant", "uuid": "x", "isApiErrorMessage": True, "apiErrorStatus": 401,
            "message": {"content": [{"type": "text", "text": "Failed to authenticate"}]}}
    write_session(cfg, [rec_user(), auth])
    r = make_relay(tmp_path, cfg, "/nonexistent", Clock(NOW))
    assert r.step() == "blocked: auth"


def test_idle_nudge_only_when_enabled(tmp_path, state_dir):
    cfg = tmp_path / "cfg"
    p = write_session(cfg, [rec_user(), rec_end()])
    os.utime(p, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))
    nxt = [[rec_user(uuid="n1"), rec_end(uuid="n2")]]
    exe = fake_claude(tmp_path, cfg, json.dumps(nxt))
    r = make_relay(tmp_path, cfg, exe, Clock(NOW))
    r.step()
    assert not (tmp_path / "calls").exists()       # no push by default
    r.nudge_idle_min = 30
    r.step()
    assert int((tmp_path / "calls").read_text()) == 1


def test_child_env_strips_parent_session_vars(monkeypatch):
    # red if: the child inherits CLAUDE_CODE_SESSION_ID etc. and acts as a nested session
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/c")
    monkeypatch.setenv("GIDEON_DEV_SESSION", "s1")       # the dev-session marker is not passed to child sessions
    env = R.child_env()
    assert "CLAUDE_CODE_SESSION_ID" not in env and "CLAUDECODE" not in env and "GIDEON_DEV_SESSION" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "/c"


def test_child_env_drops_pythonpath(monkeypatch):
    # red if: the PYTHONPATH set by the main checkout's bin/gideon-dev leaks into a worktree session -> its python imports main-checkout code
    monkeypatch.setenv("PYTHONPATH", "/main/repo/src")
    assert "PYTHONPATH" not in R.child_env()


# ---------- --agent (dispatch-started gideon-dev sessions) ----------

def test_resume_keeps_agent_when_set(tmp_path, state_dir):
    # red if: the resume command lacks --agent -> the resumed round loses the expert definition
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW - timedelta(minutes=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="after")]]))
    r = make_relay(tmp_path, cfg, exe, Clock(NOW), agent="gideon-dev")
    r.step()
    argv = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-dev"
    assert argv[:3] == ["-p", "--resume", SID]


def test_resume_without_agent_has_no_agent_flag(tmp_path, state_dir):
    # red if: a plain watch (no --agent) still forces --agent and turns an interactive session into another expert
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW - timedelta(minutes=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="after")]]))
    make_relay(tmp_path, cfg, exe, Clock(NOW)).step()
    argv = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())["argv"]
    assert "--agent" not in argv


def test_cli_relay_agent_flag_reaches_relay_and_background_argv(tmp_path, state_dir, monkeypatch):
    # red if: the CLI accepts --agent but does not pass it to Relay, or background start drops it from argv
    from gideon.dev import cli as DCLI
    a = DCLI.build_parser().parse_args(["relay", "run", "--session", SID, "--cwd", str(tmp_path),
                                        "--config-dir", str(tmp_path), "--agent", "gideon-dev"])
    assert DCLI._relay_from_args(a).agent == "gideon-dev"
    seen = {}
    monkeypatch.setattr(R, "start_detached", lambda argv, sid: seen.setdefault("argv", argv) and 4242)
    assert DCLI.main(["relay", "start", "--session", SID, "--cwd", str(tmp_path), "--config-dir", str(tmp_path),
                      "--agent", "gideon-dev"]) == 0
    argv = seen["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-dev"


# ---------- dispatch-started sessions (session starting its own relay steals the lock -> dispatch misjudges) ----------

def test_relay_start_in_dispatch_session_is_noop(tmp_path, state_dir, monkeypatch, capsys):
    # red if: a dispatch session following AGENTS step 4 still starts a background relay -> steals the lock and
    # dispatch misjudges verification; or a different session / non-dispatch session is swallowed too
    from gideon.dev import cli as DCLI
    started = []
    monkeypatch.setattr(R, "start_detached", lambda argv, sid: started.append(sid) or 4242)

    def no_run(self):
        started.append("run:" + self.session_id)       # foreground relay run actually started (not a no-op)
        return "done: x"
    monkeypatch.setattr(R.Relay, "run", no_run)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    monkeypatch.setenv(R.DISPATCH_ENV, SID)
    assert DCLI.main(["relay", "start", "--nudge-idle-min", "20", "--config-dir", str(tmp_path)]) == 0
    assert DCLI.main(["relay", "run", "--config-dir", str(tmp_path)]) == 0
    assert started == [] and "watched by gideon-dev dispatch" in capsys.readouterr().out
    assert not (state_dir / "relay" / SID / "relay.lock").exists()
    other = "11111111-0000-1111-2222-333333333333"
    assert DCLI.main(["relay", "start", "--session", other, "--cwd", str(tmp_path),
                      "--config-dir", str(tmp_path)]) == 0
    assert started == [other]
    monkeypatch.delenv(R.DISPATCH_ENV)
    assert DCLI.main(["relay", "start", "--cwd", str(tmp_path), "--config-dir", str(tmp_path)]) == 0
    assert started == [other, SID]


def test_child_env_drops_dispatch_marker_but_resume_adds_extra_env(tmp_path, state_dir, monkeypatch):
    # red if: a plain relay passes an inherited GIDEON_DISPATCH_SESSION down (another session's relay start gets swallowed);
    # or dispatch's resume / repair round omits it (relay start inside the resumed session can steal the lock again)
    monkeypatch.setenv(R.DISPATCH_ENV, "x")
    assert R.DISPATCH_ENV not in R.child_env()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    exe = tmp_path / "env-claude"
    exe.write_text("#!/usr/bin/env python3\nimport os, json\n"
                   f"open({str(tmp_path / 'seen')!r}, 'w').write(os.environ.get({R.DISPATCH_ENV!r}, ''))\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    r = make_relay(tmp_path, cfg, str(exe), Clock(NOW), extra_env={R.DISPATCH_ENV: SID})
    r.resume("t")
    assert (tmp_path / "seen").read_text() == SID


def test_kick_resumes_once_under_lock_then_watches(tmp_path, state_dir):
    # red if: the dispatch repair round (kick) does not resume / resumes outside the lock / does not return to watching until a marker
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])          # session ended normally, not limited: only kick resumes it
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="fixed")]]))
    clock = Clock(NOW)
    r = make_relay(tmp_path, cfg, exe, clock, kick="verify_repair_1", prompt="fix {done_cmd}")

    def bounded(s):                                       # if kick is ignored run() idles forever: do not hang the test
        if len(clock.slept) > 50:
            raise AssertionError("kick did not resume; relay is idling")
        clock.sleep(s)
    r.sleep = bounded
    held_during = []
    real = r.resume

    def resume(reason):
        held_during.append(R.lock_held(r.sdir))
        rc = real(reason)
        R.write_marker(SID, R.DONE, "fixed")
        return rc
    r.resume = resume
    assert r.run().startswith("done")
    assert int((tmp_path / "calls").read_text()) == 1 and held_during == [True] and r.kick == ""
    argv = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())["argv"]
    assert argv[-1].startswith("fix ") and "relay done --session " + SID in argv[-1]


def test_marker_landing_before_resume_prevents_nudge(tmp_path, state_dir):
    # a blocked/done marker landing after step() but before claude starts -> no resume prompt may be sent.
    # red if: the marker check in _resume_and_check / resume is removed (the fake claude gets called)
    cfg = tmp_path / "cfg"
    p = write_session(cfg, [rec_user(), rec_end()])
    os.utime(p, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_user(uuid="n1"), rec_end(uuid="n2")]]))
    r = make_relay(tmp_path, cfg, exe, Clock(NOW), nudge_idle_min=30)
    R.write_marker(SID, R.BLOCKED, "needs the owner")
    assert r._resume_and_check("idle", "a1").startswith("blocked")
    assert r.resume("idle") == 0
    assert not (tmp_path / "calls").exists()


# ---------- process already killed ----------

def _active_session(cfg):
    tool = {"type": "assistant", "uuid": "t1", "timestamp": "2026-10-17T07:01:00Z",
            "message": {"stop_reason": "tool_use", "content": []}}
    p = write_session(cfg, [rec_user(), tool])
    os.utime(p, (NOW.timestamp() - 600, NOW.timestamp() - 600))      # idle 10 minutes
    return "t1"


def test_active_with_dead_process_nudges_on_short_threshold(tmp_path, state_dir):
    # red if: after the first run / resume is killed with -9, a trailing tool call still waits max(3×nudge, 1h) as ACTIVE
    cfg = tmp_path / "cfg"
    uuid = _active_session(cfg)
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="n2")]]))
    r = make_relay(tmp_path, cfg, exe, Clock(NOW), nudge_idle_min=20)
    r.own_last_uuid = uuid
    r.step()
    assert not (tmp_path / "calls").exists()          # process alive: ACTIVE still waits 1 hour
    r.proc_gone = True
    r.step()
    assert int((tmp_path / "calls").read_text()) == 1  # process dead: 10 minutes >= 120 s, so resume


def test_timeout_kill_sets_proc_gone_and_calls_hook(tmp_path, state_dir):
    # red if: a resume killed on run_timeout_sec does not set proc_gone / call back (no record, no Bark)
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    exe = tmp_path / "slow-claude"
    exe.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    seen = []
    r = make_relay(tmp_path, cfg, str(exe), Clock(NOW), run_timeout_sec=1)
    r.on_timeout = lambda rc, rnd: seen.append((rc, rnd))
    assert r.resume("t") == -9
    assert r.proc_gone and seen == [(-9, 1)]


def test_resume_carries_model_only_when_set(tmp_path, state_dir):
    # red if: resume drops --model (the dispatch session falls back to the default model) / a plain watch forces --model
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW - timedelta(minutes=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="after")]]))
    make_relay(tmp_path, cfg, exe, Clock(NOW), agent="gideon-dev", model="claude-opus-5-5").step()
    argv = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert R.Relay(session_id=SID, cwd=tmp_path, config_dir=cfg).model == ""


def test_resume_carries_effort_only_when_set(tmp_path, state_dir):
    # red if: resume drops --effort (falls back to the CLI default effort) / forces --effort when unset
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(resets=int((NOW - timedelta(minutes=1)).timestamp()))])
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="after")]]))
    make_relay(tmp_path, cfg, exe, Clock(NOW), agent="gideon-dev", model="claude-opus-5-5", effort="xhigh").step()
    argv = json.loads((state_dir / "relay" / SID / "run-001.json").read_text())["argv"]
    assert argv[argv.index("--effort") + 1] == "xhigh" and argv[argv.index("--model") + 1] == "claude-opus-5-5"
    plain = R.Relay(session_id=SID, cwd=tmp_path, config_dir=cfg)
    assert plain.effort == "" and plain.model_args() == []
