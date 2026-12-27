# -*- coding: utf-8 -*-
"""Judging session transcripts / banners / Cloudflare / codex reset times goes to the account pool (bl-7668ccdb, pool v0.23): quota.py keeps no word lists and doesn't import model_accounts;
pool unreachable = UNKNOWN (relay sleeps a beat and re-judges, ⛔ fall back to local criteria). Replies are really recorded (tests/poolreplay.py); unreachable uses a fake `call`. Each case notes "what change turns it red"."""
from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon.agents import poolclient as PC
from gideon.dev import ask as A
from gideon.dev import codexdev as CXD
from gideon.dev import quota as Q
from gideon.dev import relay as R
from tests.test_relay import Clock, make_relay, rec_end, rec_limit, rec_user, write_session

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 17, 8, 0, tzinfo=timezone.utc)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def down(monkeypatch):
    """The whole pool is unreachable (judging endpoint too)."""
    def boom(*a, **k):
        raise PC.PoolUnreachable("test: account pool unreachable")
    monkeypatch.setattr(PC, "call", boom)
    monkeypatch.setattr(PC, "_down_until", 0.0)


class Spy:
    """Record the arguments of `call`, return a fixed pool reply."""
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, tool, args=None, **kw):
        self.calls.append((tool, dict(args or {})))
        return self.reply


# ---------------- lock: local word lists / model_accounts are gone ----------------

def test_quota_has_no_local_vocabulary_and_no_model_accounts():
    # Red if: someone adds local transcript / banner / Cloudflare word lists or a model_accounts import back to quota.py (two places to sync on pool upgrades again)
    src = (ROOT / "src/gideon/dev/quota.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    after_doc = src.splitlines()[tree.body[0].end_lineno:]                    # drop the module docstring (it mentions the removed criteria)
    code = "\n".join(re.sub(r"\s#.*$", "", ln) for ln in after_doc if not ln.lstrip().startswith("#"))
    assert not re.search(r"^\s*(?:from|import)\s+model_accounts", code, re.M)
    for marker in ("re.compile", "isSidechain", "quotaLimits", "resetsAt", "cf-ray", "ray id", "not logged in", "hit your"):
        assert marker.lower() not in code.lower(), f"quota.py has a local criterion again: {marker!r}"
    for name in ("BANNER_RE", "AUTH_RE", "CLOUDFLARE_RE", "FATAL_RE"):
        assert not hasattr(Q, name)
    assert "src/gideon/dev/quota.py" not in PC.LEGACY_IMPORTERS


# ---------------- transcript: send the tail, map the result ----------------

def test_session_state_sends_only_the_tail_within_the_pool_limit(tmp_path, monkeypatch):
    # Red if: the whole big file is sent to the pool as is (over 256 KiB rejected = never judged) / a half JSON first line is sent after truncation / now lacks a time zone
    big = tmp_path / "s.jsonl"
    lines = [json.dumps(rec_user(uuid=f"u{i}")) for i in range(6000)]
    big.write_text("\n".join(lines) + "\n")
    assert big.stat().st_size > PC.TRANSCRIPT_MAX_BYTES
    spy = Spy({"result": {"session": {"state": "active", "at": 1792220400.0, "uuid": "u5999", "cloudflare": False}}})
    monkeypatch.setattr(PC, "call", spy)
    st = Q.session_state(big, now=NOW)
    (tool, args), = spy.calls
    assert tool == "classify_output" and args["family"] == "claude" and args["now"] == NOW.timestamp()
    text = args["transcript_text"]
    assert len(text.encode()) <= PC.TRANSCRIPT_MAX_BYTES and text.splitlines()[-1] == lines[-1]
    assert all(json.loads(ln) for ln in text.splitlines())          # no half-cut first line
    assert st.state == Q.ACTIVE and st.uuid == "u5999" and st.at == datetime.fromtimestamp(1792220400.0, timezone.utc)


def test_session_state_maps_limited_with_structured_reset_and_cloudflare_flag(tmp_path, monkeypatch):
    # Red if: the reply fields resets_at / limit_type / cloudflare aren't mapped into SessionState (relay can't read the reset time or recognize Cloudflare)
    p = write_session(tmp_path, [rec_user(), rec_limit(resets=1792000000)])
    spy = Spy({"result": {"session": {"state": "limited", "at": 1.0, "resets_at": 1792000000.0, "limit_type": "five_hour",
                                       "detail": "x", "uuid": "L1", "cloudflare": False}}})
    monkeypatch.setattr(PC, "call", spy)
    st = Q.session_state(p, now=NOW)
    assert (st.state, st.limit_type, st.uuid) == (Q.LIMITED, "five_hour", "L1")
    assert st.resets_at == datetime.fromtimestamp(1792000000, timezone.utc) and st.cloudflare is False
    monkeypatch.setattr(PC, "call", Spy({"result": {"session": {"state": "transient", "detail": "403", "uuid": "c", "cloudflare": True}}}))
    cf = Q.session_state(p, now=NOW)
    assert cf.state == Q.TRANSIENT and cf.cloudflare is True


def test_empty_or_missing_transcript_is_empty_without_asking_the_pool(tmp_path, monkeypatch):
    # Red if: unreadable / empty files are still sent to the pool (pool answers "give at least one" error → treated as UNKNOWN, re-judged forever)
    spy = Spy({})
    monkeypatch.setattr(PC, "call", spy)
    empty = tmp_path / "e.jsonl"
    empty.write_text("")
    assert Q.session_state(empty).state == Q.EMPTY and Q.session_state(tmp_path / "nope.jsonl").state == Q.EMPTY
    assert spy.calls == []


# ---------------- unreachable = UNKNOWN, no local fallback ----------------

def test_pool_down_is_unknown_everywhere_never_a_local_guess(tmp_path, down):
    # Red if: with the pool unreachable it falls back to local criteria (judging a limit banner / session) or raises into the relay loop
    p = write_session(tmp_path, [rec_user(), rec_limit(resets=int((NOW + timedelta(hours=2)).timestamp()))])
    assert Q.session_state(p, now=NOW).state == Q.UNKNOWN
    assert Q.classify_record(rec_limit(), now=NOW).state == Q.UNKNOWN
    assert Q.parse_banner_reset("You've hit your session limit · resets 6pm (America/Vancouver)", now=NOW) is None
    assert Q.is_cloudflare("<title>Attention Required! | Cloudflare</title>") is False
    rate = {"primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 4100000000}}
    assert CXD.limit_reset(rate, NOW) == (None, "")
    assert A._looks_like_bare_banner("Not logged in · Please run /login") is False


def test_non_conversation_record_is_unknown_not_a_state(monkeypatch):
    # Red if: the pool's "not a user / assistant record" tool error is raised to the caller
    monkeypatch.setattr(PC, "call", lambda *a, **k: (_ for _ in ()).throw(PC.PoolToolError("classify_output", "transcript_record must be a conversation record")))
    assert Q.classify_record({"type": "system", "uuid": "s"}).state == Q.UNKNOWN


# ---------------- relay: UNKNOWN sleeps a beat and re-judges ----------------

def test_relay_unknown_state_waits_a_beat_and_never_resumes(tmp_path, state_dir, monkeypatch):
    # Red if: an unjudgeable session state counts as "progress / stuck" and gets resumed (pool down briefly → claude pushed for nothing, burning quota), or UNKNOWN is wrapped up as ENDED
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    ck = Clock(NOW)
    r = make_relay(tmp_path, cfg, "/nonexistent/claude", ck, nudge_idle_min=1)
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.UNKNOWN, detail="PoolUnreachable"))
    ck.t += timedelta(days=1)
    assert r.step() is None and ck.slept == [R.POLL_SEC]
    assert "state_unknown" in (r.sdir / "events.jsonl").read_text(encoding="utf-8")


def test_sleep_until_does_not_treat_unknown_as_progress(tmp_path, state_dir, monkeypatch):
    # Red if: UNKNOWN's empty uuid ≠ baseline → while waiting for the limit to lift, "session resumed by someone else" is misreported and it wakes early to re-judge
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    ck = Clock(NOW)
    r = make_relay(tmp_path, cfg, "/nonexistent/claude", ck)
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.UNKNOWN))
    assert r.sleep_until(NOW + timedelta(minutes=3), "u-baseline") == "ok"


def test_relay_cloudflare_uses_the_pool_flag_not_detail_text(tmp_path, state_dir, monkeypatch):
    # Red if: relay matches Cloudflare on the detail text itself again (pool-flagged cloudflare transient errors treated as plain / plain treated as Cloudflare)
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    ck = Clock(NOW)
    r = make_relay(tmp_path, cfg, "/nonexistent/claude", ck)
    monkeypatch.setattr(r, "sleep_until", lambda until, uuid: "stop")
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.TRANSIENT, detail="Attention Required! | Cloudflare", uuid="x"))
    assert r.step() is None and r.transient_n == 1                              # pool didn't flag cloudflare: plain transient backoff
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.TRANSIENT, detail="x", uuid="y", cloudflare=True))
    assert r.step() is None
    ev = (r.sdir / "events.jsonl").read_text(encoding="utf-8")
    assert ev.count("transient_wait") == 1 and ev.count("cloudflare_wait") == 1        # only the second beat takes Cloudflare backoff (pool flagged it)


# ---------------- banner / codex window ----------------

def test_banner_reset_asks_the_pool_with_tz_and_now(monkeypatch):
    # Red if: banners are parsed locally (without now / tz, a banner without zone name is read in the wrong zone)
    spy = Spy({"result": {"kind": "rate_limited", "resets_at": 1792501200.0}})
    monkeypatch.setattr(PC, "call", spy)
    got = Q.parse_banner_reset("You've hit your weekly limit · resets Oct 20 at 6am (America/Vancouver)", now=NOW)
    assert got == datetime(2026, 10, 20, 13, 0, tzinfo=timezone.utc)
    (tool, args), = spy.calls
    assert tool == "classify_text" and args["scope"] == "banner" and args["family"] == "claude" and args["now"] == NOW.timestamp()


def test_codex_limit_reset_sends_the_event_with_its_own_timestamp(monkeypatch):
    # Red if: the event time is missing (pool treats windows before now as expired) / reply windows aren't labeled five_hour / seven_day / local comparison again
    spy = Spy({"result": {"kind": "rate_limited", "resets_at": 4100000000.0, "rate_limits": {"windows": [
        {"name": "primary", "window_mins": 300, "resets_at": 4100000000.0}, {"name": "secondary", "window_mins": 10080, "resets_at": 4100260335.0}]}}})
    monkeypatch.setattr(PC, "call", spy)
    rate = {"primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 4100000000},
            "secondary": {"used_percent": 67.0, "window_minutes": 10080, "resets_at": 4100260335}}
    got = CXD.limit_reset(rate, NOW)
    assert got == (datetime.fromtimestamp(4100000000, timezone.utc), "five_hour")
    (tool, args), = spy.calls
    ev = json.loads(args["text"])
    assert tool == "classify_text" and args["family"] == "codex" and ev["timestamp"] == "2026-10-17T08:00:00Z"
    assert ev["payload"]["rate_limits"] == rate


# ---------------- added in review round 1 ----------------

def test_relay_unknown_for_too_long_blocks_instead_of_waiting_forever(tmp_path, state_dir, monkeypatch):
    # Red if: the pool can never judge (old pool lacks session / tool 4xx / wrong key, none trips the breaker) and relay sleeps forever, the backlog item stays "running"
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    ck = Clock(NOW)
    r = make_relay(tmp_path, cfg, "/nonexistent/claude", ck)
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.UNKNOWN, detail="no session in the pool reply"))
    why = None
    for _ in range(R.UNKNOWN_STATE_MAX):
        why = r.step()
        if why:
            break
    assert why and why.startswith("blocked:") and r.unknown_state_n == R.UNKNOWN_STATE_MAX
    assert R.marker(r.sdir)[0] == R.BLOCKED
    assert (r.sdir / "events.jsonl").read_text(encoding="utf-8").count("state_unknown") <= 1 + R.UNKNOWN_STATE_MAX // 20   # no log spam


def test_unknown_streak_resets_when_the_pool_answers_again(tmp_path, state_dir, monkeypatch):
    # Red if: the consecutive count isn't reset (scattered small failures add up to the threshold and block a healthy item)
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_end()])
    r = make_relay(tmp_path, cfg, "/nonexistent/claude", Clock(NOW))
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.UNKNOWN))
    for _ in range(5):
        r.step()
    assert r.unknown_state_n == 5
    monkeypatch.setattr(r, "state_of", lambda sf: Q.SessionState(Q.ACTIVE, uuid="a"))
    r.step()
    assert r.unknown_state_n == 0


def test_last_record_bigger_than_the_pool_limit_is_unknown_not_empty(tmp_path, monkeypatch):
    # Red if: when the last record (big image / big tool_result) exceeds 250KB the tail is cut to empty → judged EMPTY, relay counts "no progress" and wrongly blocks
    monkeypatch.setattr(PC, "call", Spy({}))
    p = tmp_path / "big.jsonl"
    p.write_text(json.dumps(rec_user()) + "\n" + json.dumps({**rec_end(), "pad": "x" * (PC.TRANSCRIPT_MAX_BYTES + 10)}) + "\n")
    st = Q.session_state(p)
    assert st.state == Q.UNKNOWN and "exceeds" in st.detail


def test_zone_name_utc_and_iana_and_fixed_offset():
    # Red if: a UTC / fixed-offset tz is silently dropped and the pool reads zone-less banners in its own default zone
    from zoneinfo import ZoneInfo
    assert Q.zone_name(ZoneInfo("America/Vancouver")) == "America/Vancouver"
    assert Q.zone_name(timezone.utc) == "UTC" and Q.zone_name(timezone(timedelta(hours=-7))) == ""


def test_codex_limit_type_survives_odd_window_values_and_float_drift(monkeypatch):
    # Red if: a non-numeric window_mins raises ValueError into the relay loop / a float-vs-int resets_at mismatch fails to label five_hour
    monkeypatch.setattr(PC, "call", Spy({"result": {"kind": "rate_limited", "resets_at": 4100000000.0, "rate_limits": {"windows": [
        {"name": "x", "window_mins": "n/a", "resets_at": 4100000000}, {"name": "primary", "window_mins": 300, "resets_at": 4100000000.4}]}}}))
    assert CXD.limit_reset({"primary": {"used_percent": 100}}, NOW) == (datetime.fromtimestamp(4100000000, timezone.utc), "five_hour")


def test_bare_banner_survives_redacted_hit_line(monkeypatch):
    # Red if: the pool's hit line is masked (token fragment changed), whole-line equality fails → a real banner is saved as the expert's answer
    tok = "sk-ant-" + "oat01-REAL1234567890"                                  # assembled: no secret-shaped strings in the repo (test_no_secrets)
    text = f"Failed to authenticate. API Error: 401 token {tok}"
    monkeypatch.setattr(PC, "call", Spy({"result": {"kind": "auth_failed", "lines": {"auth_failed": ["Failed to authenticate. API Error: 401 token ***"]}}}))
    assert A._looks_like_bare_banner(text) is True


def test_selfheal_cf_ray_needs_a_403(tmp_path):
    # Red if: a lone cf-ray (also in 401 auth failure headers) counts as a Cloudflare block page → real auth failure backed off and redispatched; or a cf-ray with 403 isn't recognized
    from gideon.dev import selfheal as SH
    assert SH.is_cloudflare_block("blocked: auth;API Error: 403 Forbidden cf-ray: 8f00aa11bb22cc33-YVR")
    assert not SH.is_cloudflare_block("blocked: auth;API Error: 401 Invalid bearer token cf-ray: 8f00aa11bb22cc33-YVR")


def test_tail_text_stays_within_the_pool_limit_even_with_bad_bytes(tmp_path):
    # Red if: tail cut by file bytes, decoded with errors=replace, bad bytes become U+FFFD (3 bytes) and push the text past 256 KiB → pool errors, UNKNOWN forever
    p = tmp_path / "bad.jsonl"
    p.write_bytes((b'{"type":"user","uuid":"u","message":{"content":"' + b"\xff" * 400 + b'"}}\n') * 800)
    text = Q.read_tail_text(p)
    assert 0 < len(text.encode()) <= PC.TRANSCRIPT_MAX_BYTES and text.endswith("}}\n")


def test_selfheal_cf_noise_covers_cf_ray_clause(tmp_path):
    # Red if: the "403 … cf-ray: xxx" clause of a blocker is recognized as a block page but not stripped as boilerplate → the leftover ray id is pushed to Alex as "another real blocker"
    from gideon.dev import selfheal as SH
    assert SH._cf_noise().sub("", "cf-ray: 8f00aa11bb22cc33-YVR").strip(" :;") == ""
