# -*- coding: utf-8 -*-
"""Failure / rate-limit judgement delegated to the pool: criteria live only in the pool's `classify_text` / `classify_output`, Gideon keeps no word list;
pool unreachable = unknown, ⛔ no fallback to a local word list. Real replies replayed from tests/fixtures/pool_classify_replay.json; unreachable uses fake transport."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon.agents import acctfault as AF
from gideon.agents import agy as AG
from gideon.agents import claude as CL
from gideon.agents import codex as CX
from gideon.agents import poolclient as PC
from gideon.dev import codexdev as CXD
from gideon.dev import quota as Q
from gideon.dev import agydev as AD

ROOT = Path(__file__).resolve().parents[1]
BYOK = ('{"type":"error","error":{"message":"This organization cannot be used for Codex usage because it is enrolled in '
        'the monthly API Credits benefit with ChatGPT subscriptions. To enable Codex usage, an Organization Owner must '
        'cancel the benefit on https://platform.openai.com/settings/organization/billing/overview.","type":'
        '"invalid_request_error","param":null,"code":"codex_byok_restricted_by_api_credit_promo"},"status":400}')
LIMIT = "You've hit your usage limit. try again at 10:00 PM"


def _ok(res):
    return {"result": res}


class Calls:
    def __init__(self, reply=None, exc: Exception | None = None):
        self.reply, self.exc, self.calls = reply, exc, []

    def __call__(self, tool, args=None, **kw):
        self.calls.append((tool, dict(args or {}), kw))
        if self.exc is not None:
            raise self.exc
        return self.reply


@pytest.fixture
def down(monkeypatch):
    """Pool unreachable: every call raises PoolUnreachable."""
    c = Calls(exc=PC.PoolUnreachable("cannot reach the pool"))
    monkeypatch.setattr(PC, "call", c)
    return c


# ---------------- mapping ----------------

@pytest.mark.parametrize("kind,org_as,want", [
    ("rate_limited", "auth", "limited"), ("quota_exhausted", "auth", "auth"), ("auth_failed", "auth", "auth"),
    ("org_restricted", "auth", "auth"), ("org_restricted", "limited", "limited"), ("overloaded", "auth", "transient"),
    ("", "auth", ""),
])
def test_judge_text_maps_pool_kind(monkeypatch, kind, org_as, want):
    # Red if: pool kind mapped wrong (no money as a limit that resets / org restriction as resettable / overload cooling the account as broken)
    c = Calls(_ok({"kind": kind, "resets_at": 1800000000.5, "fix": "plain words"}))
    monkeypatch.setattr(PC, "call", c)
    v = PC.judge_text("boom", "any", "full", org_as=org_as)
    assert v.fault == want and v.fix == "plain words" and v.resets_at == 1800000000.5
    assert c.calls[0][0] == "classify_text" and c.calls[0][1] == {"text": "boom", "family": "any", "scope": "full"}


def test_empty_text_never_asks_the_pool(monkeypatch):
    # Red if: empty text still asks the pool (no failure text = no fault; a wasted network call)
    c = Calls(_ok({"kind": "rate_limited"}))
    monkeypatch.setattr(PC, "call", c)
    assert PC.judge_text("  ", "any", "full").fault == "" and AF.account_fault(None) == "" and c.calls == []


def test_agy_failure_kind_goes_through_classify_output(monkeypatch):
    # Red if: agy failure classification still reads a local word list / rc, stderr not passed to the pool
    c = Calls(_ok({"failure_kind": "tool_429"}))
    monkeypatch.setattr(PC, "call", c)
    assert AG.failure_kind('{"status":"ERROR"}', "429 from tool", 1) == "tool_429"
    tool, args, _ = c.calls[0]
    assert tool == "classify_output" and args["family"] == "agy" and args["rc"] == 1 and args["stderr"] == "429 from tool"


# ---------------- replay comparison (real replies) ----------------

def test_replayed_verdicts_match_the_old_local_words():
    # existing samples through the pool API match the old local word list (difference: insufficient_quota old limited → now auth, see test_account_fault comment)
    assert AF.account_fault(BYOK) == AF.AUTH and CX.classify(BYOK) == "auth"
    assert CX.classify(LIMIT) == "rate_limited" and AF.account_fault(LIMIT) == AF.LIMITED
    assert AF.account_fault("stream disconnected before completion") == "" and CX.classify("stream disconnected") == "failed"
    assert CL.classify_failure("You've hit your session limit · resets 3pm (America/Vancouver)") == "rate_limited"
    assert CL.classify_failure("API Error: 529 overloaded_error") == "transient"
    assert AG.reset_seconds("Individual quota reached. Resets in 65h1m37s.") == 65 * 3600 + 60 + 37


# ---------------- pool unreachable = unknown, ⛔ no local word list fallback ----------------

def test_unreachable_pool_is_unknown_everywhere(down):
    # Red if: quietly falls back to a local word list when unreachable (revoked / limit text still judged), or treats it as "not the account" (judged failed, keeps using a bad account)
    assert AF.account_fault(BYOK) == AF.UNKNOWN
    assert CX.classify(LIMIT) == "unknown"
    assert CL.classify_failure(LIMIT) == "unknown"
    assert AG.failure_kind("", "Resets in 1h RESOURCE_EXHAUSTED", 1) == "unknown"
    assert AG.parse("", "RESOURCE_EXHAUSTED: quota reached", 1)[0] == "unknown"
    assert AG.reset_seconds("Resets in 1h") == 0.0
    assert AF.plain_ask(BYOK) == AF._GENERIC_ASK


@pytest.mark.parametrize("exc", [PC.PoolAuthError("no key"), PC.PoolToolError("classify_text", "boom"), PC.PoolError("no address")])
def test_auth_and_tool_errors_are_unknown_too(monkeypatch, exc):
    # Red if: missing key / tool error raised into the caller (a runner tier blows up) instead of unknown and moving up
    monkeypatch.setattr(PC, "call", Calls(exc=exc))
    assert CX.classify(LIMIT) == "unknown"


#: malformed pool replies: result.content not a list / item text not a string / verdict not an object
_MALFORMED = [
    {"content": 5}, {"content": "boom"}, {"content": {"type": "text", "text": "x"}},
    {"content": [{"type": "text", "text": 7}]}, {"content": [{"type": "text"}]},
]


@pytest.mark.parametrize("result", _MALFORMED)
def test_unwrap_turns_malformed_content_into_pool_tool_error(result):
    # Red if: _unwrap raises bare TypeError / AttributeError on malformed result.content (not PoolError, except PoolError misses it)
    with pytest.raises(PC.PoolToolError):
        PC._unwrap("classify_text", {"result": result})


@pytest.mark.parametrize("result", _MALFORMED)
def test_judge_folds_malformed_pool_reply_into_unknown(monkeypatch, result):
    # Red if: on a malformed reply judge_text / judge_agy raise TypeError / AttributeError into the relay / dispatch loops (no try there) instead of unknown
    # conftest replaces call with a replay; here replaced by "the unwrap step of the real call" fed malformed replies
    monkeypatch.setattr(PC, "call", lambda tool, args=None, **kw: PC._unwrap(tool, {"result": result}))
    assert PC.judge_text("boom", "any", "full").unknown
    monkeypatch.setattr(PC, "_down_until", 0.0)
    assert PC.judge_agy("", "x", 1).unknown


@pytest.mark.parametrize("exc", [TypeError("x"), AttributeError("x")])
def test_judge_folds_stray_type_and_attribute_errors_into_unknown(monkeypatch, exc):
    # Red if: a bare TypeError / AttributeError that slipped past _unwrap in call escapes the judge entry points
    monkeypatch.setattr(PC, "call", Calls(exc=exc))
    assert PC.judge_text("boom", "any", "full").unknown
    monkeypatch.setattr(PC, "_down_until", 0.0)
    assert PC.judge_agy("", "x", 1).unknown


def test_unknown_is_not_an_account_fault_for_relay(down):
    # Red if: relay / dispatch test account fault by truthiness, so unknown (truthy) counts as LIMITED and switches / cools a good account
    assert AF.UNKNOWN not in AF.FAULTS and AF.account_fault("whatever failed") not in AF.FAULTS


def test_session_state_unknown_is_fatal_candidate_not_transient(down):
    # Red if: codex / agy failure with pool unreachable judged TRANSIENT directly (bypasses relay's unknown count; long outage = endless reruns burning quota);
    # or treated as a real FATAL (not marked candidate, parked even after the pool returns). Candidate = FATAL + pool_unknown, fatal_hint records a local FATAL_RE hit
    for st in (CXD._classify("maximum context length exceeded", None, None, "u"), AD._classify("maximum context length exceeded", None, "u", None)):
        assert st.state == Q.FATAL and st.pool_unknown and st.fatal_hint
    for st in (CXD._classify("some weird failure", None, None, "u"), AD._classify("some weird failure", None, "u", None)):
        assert st.state == Q.FATAL and st.pool_unknown and not st.fatal_hint


def test_attempt_status_unknown_falls_through_the_runner(down):
    # Red if: the codex tier raises / hangs on unknown instead of returning an Attempt so the runner moves up
    from gideon.agents.base import Attempt
    assert Attempt("codex", CX.classify("x failed"), "").status == "unknown"


def _relay_of(tmp_path, monkeypatch, sid):
    from tests.test_account_fault import AccountCodex, Pool, PoolAuth, _fake_round, _relay
    pool = Pool()
    auth = PoolAuth(tmp_path / "h", pool)
    auth.pick()
    cx = AccountCodex(tmp_path / "h", auth)
    monkeypatch.setattr(CXD, "run_round", _fake_round(lambda: cx))
    rl = _relay(tmp_path, sid, auth, cx)
    waited = []
    monkeypatch.setattr(rl, "sleep_until", lambda until, uuid: waited.append(until) or "stop")   # no real sleep for transient waits
    return rl, pool, waited


def test_relay_fatal_with_pool_down_is_transient_not_parked(tmp_path, monkeypatch, down):
    # Red if: with the pool unreachable, FATAL text (401 / org restriction) is still written as BLOCKED and parked (old trap: many items stopped in one night);
    # unreachable may only mean transient wait and re-judge next beat, no park, no account switch
    from gideon.dev import relay as R
    rl, pool, waited = _relay_of(tmp_path, monkeypatch, "pj-1")
    monkeypatch.setattr(rl, "state_of", lambda sf: Q.SessionState(Q.FATAL, detail=BYOK[-300:], uuid="u"))
    why = rl.step()
    assert waited and not (why or "").startswith("blocked") and R.marker(rl.sdir) is None and pool.reports == [] and rl.fault is None


@pytest.mark.parametrize("engine", ["codex", "agy"])
@pytest.mark.parametrize("text", ["maximum context length exceeded", "some weird failure"])
def test_relay_codex_agy_unknown_gives_up_after_the_cap(tmp_path, monkeypatch, down, engine, text):
    # Red if: codex / agy sessions are always TRANSIENT while the pool is unreachable and relay's unknown count ignores them
    # (UNKNOWN_FATAL_MAX covered Claude only), so really fatal / limited sessions rerun forever;
    # now: re-judged as transient for the first UNKNOWN_FATAL_MAX beats, then parked as FATAL if still unjudged
    from gideon.dev import relay as R
    rl, pool, waited = _relay_of(tmp_path, monkeypatch, f"pj-cap-{engine}")
    cls = (lambda: CXD._classify(text, None, None, "u")) if engine == "codex" else (lambda: AD._classify(text, None, "u", None))
    monkeypatch.setattr(rl, "state_of", lambda sf: cls())
    for _ in range(R.UNKNOWN_FATAL_MAX):
        assert rl.step() is None and R.marker(rl.sdir) is None
    assert rl.step() == "blocked: fatal api error" and pool.reports == []


@pytest.mark.parametrize("engine", ["codex", "agy"])
@pytest.mark.parametrize("text,parks", [("maximum context length exceeded", True), ("some weird failure", False)])
def test_relay_codex_agy_pool_back_falls_to_local_hint(tmp_path, monkeypatch, engine, text, parks):
    # Red if: after the pool returns the candidate is still parked as is (transient error with no account fault treated as permanent), or a real local FATAL_RE hit is rerun endlessly
    from gideon.dev import relay as R
    rl, pool, waited = _relay_of(tmp_path, monkeypatch, f"pj-back-{engine}-{parks}")
    cls = (lambda: CXD._classify(text, None, None, "u")) if engine == "codex" else (lambda: AD._classify(text, None, "u", None))
    monkeypatch.setattr(PC, "call", Calls(exc=PC.PoolUnreachable("down")))
    st = cls()
    monkeypatch.setattr(PC, "_down_until", 0.0)                   # breaker released
    monkeypatch.setattr(PC, "call", Calls(_ok({"kind": ""})))     # pool back: no account fault found
    monkeypatch.setattr(rl, "state_of", lambda sf: st)
    rl.unknown_fatal_n = 2
    why = rl.step()
    assert rl.unknown_fatal_n == 0
    if parks:
        assert why == "blocked: fatal api error"
    else:
        assert why is None and R.marker(rl.sdir) is None


# ---------------- lock: local word list deleted ----------------

def test_local_vocabularies_are_gone():
    # Red if: someone adds a local rate-limit / auth word list back (two places to keep in sync on pool upgrades)
    for rel in ("src/gideon/agents/acctfault.py", "src/gideon/agents/agy.py", "src/gideon/agents/codex.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        for marker in ("insufficient_quota", "RESOURCE_EXHAUSTED", "token_revoked", "usage limit exceeded", "Resets in\\s", "run 'agy' to log in"):
            assert marker not in src, f"{rel} has a local word list again {marker!r}"
    for name in ("QUOTA_RE", "AUTH_RE", "RESET_RE"):
        assert not hasattr(AG, name)
    assert not hasattr(AF, "LIMIT_RE") and not hasattr(AF, "AUTH_RE")
    cl_src = (ROOT / "src/gideon/agents/claude.py").read_text(encoding="utf-8")
    body = cl_src[cl_src.index("def classify_failure"):cl_src.index("def _normalize_claude_model")]
    assert "is_cloudflare" not in body and "model_accounts" not in body


# ---- in a rate-limit sleep relay rereads the same failure output every 60 s; must not ask the pool each beat ----
_AGY_LIMIT = "RESOURCE_EXHAUSTED: quota exceeded. Resets in 65h1m37s"


class _Tool:
    """Fake pool dispatching by tool name: classify_output returns quota_exhausted, classify_text a rate limit with resets_at."""
    def __init__(self):
        import time
        self.calls: list[str] = []
        self.t0 = time.time()     # release time must be after "now" or reset_seconds is 0

    def __call__(self, tool, args=None, **kw):
        self.calls.append(tool)
        if tool == "classify_output":
            return _ok({"failure_kind": "quota_exhausted"})
        return _ok({"kind": "rate_limited", "resets_at": self.t0 + 65 * 3600})


def test_agy_classify_asks_pool_once_across_sleep_polls(monkeypatch):
    # Red if: AD._classify calls judge_agy + judge_text with resets_at every beat (MEMO not caching it) → N beats of sleep = 2N network calls
    pool = _Tool()
    monkeypatch.setattr(PC, "call", pool)
    first = AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT)
    n = len(pool.calls)
    assert first.state == Q.LIMITED and n >= 1
    for _ in range(50):
        again = AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT)
        assert again == first
    assert len(pool.calls) == n


def test_agy_classify_new_round_is_asked_again(monkeypatch):
    # Red if: the cache key lacks this round's anchor, so the next round's same-worded limit gets the old release time
    pool = _Tool()
    monkeypatch.setattr(PC, "call", pool)
    AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT)
    n = len(pool.calls)
    nxt = AD._classify(_AGY_LIMIT, 2_000_000.0, "u2", None, stdout="", stderr=_AGY_LIMIT)
    assert len(pool.calls) > n and nxt.state == Q.LIMITED


def test_agy_classify_does_not_cache_pool_unknown(monkeypatch):
    # Red if: a FATAL candidate with the pool unreachable is cached, so the limit is never judged this round after the pool returns
    monkeypatch.setattr(PC, "call", Calls(exc=PC.PoolUnreachable("down")))
    st = AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT)
    assert st.pool_unknown
    monkeypatch.setattr(PC, "_down_until", 0.0)
    pool = _Tool()
    monkeypatch.setattr(PC, "call", pool)
    assert AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT).state == Q.LIMITED


def test_codex_classify_asks_pool_once_across_sleep_polls(monkeypatch):
    # Red if: CXD._classify calls classify_text every beat (a codex limit sleeps for tens of hours = thousands of calls)
    pool = _Tool()
    monkeypatch.setattr(PC, "call", pool)
    first = CXD._classify(LIMIT, None, None, "u1")
    n = len(pool.calls)
    assert first.state == Q.LIMITED and n >= 1
    for _ in range(50):
        assert CXD._classify(LIMIT, None, None, "u1") == first
    assert len(pool.calls) == n


def test_breaker_backs_off_longer_than_relay_poll_and_resets(monkeypatch):
    # Red if: breaker fixed at 20 s < relay's 60 s beat, so a hung pool costs a full 12 s timeout each beat; or not cleared on reply, so the first failure after recovery breaks too long
    now = [1000.0]
    monkeypatch.setattr(PC, "_clock", lambda: now[0])
    monkeypatch.setattr(PC, "_down_until", 0.0)
    down = Calls(exc=PC.PoolUnreachable("down"))
    monkeypatch.setattr(PC, "call", down)
    holds = []
    for i in range(5):
        now[0] = PC._down_until + 0.1                         # the beat right after the breaker releases
        assert PC.judge_text(f"boom {i}", "any").unknown
        holds.append(PC._down_until - now[0])
    assert holds[0] == pytest.approx(PC.DOWN_HOLD_S) and holds[-1] == pytest.approx(PC.DOWN_HOLD_MAX_S)
    assert holds == sorted(holds) and PC.DOWN_HOLD_MAX_S > 60
    n = len(down.calls)
    for _ in range(3):                                         # while broken: no network
        assert PC.judge_agy("", "x", 1).unknown
    assert len(down.calls) == n
    now[0] = PC._down_until + 0.1
    monkeypatch.setattr(PC, "call", Calls(_ok({"kind": ""})))
    PC.judge_text("recovered", "any")
    monkeypatch.setattr(PC, "call", down)
    now[0] += 1
    PC.judge_text("again", "any")
    assert PC._down_until - now[0] == pytest.approx(PC.DOWN_HOLD_S)


def test_agy_classify_does_not_cache_limited_without_reset_time(monkeypatch):
    # Red if: agy limit judged but the second call (release time) times out → LIMITED without resets_at cached, default cooldown forever after recovery
    class Flaky(_Tool):
        def __call__(self, tool, args=None, **kw):
            if tool == "classify_text" and not self.calls.count("classify_text"):
                self.calls.append(tool)
                raise PC.PoolUnreachable("timeout")
            return super().__call__(tool, args, **kw)
    monkeypatch.setattr(PC, "call", Flaky())
    st = AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT)
    assert st.state == Q.LIMITED and st.resets_at is None
    monkeypatch.setattr(PC, "_down_until", 0.0)
    assert AD._classify(_AGY_LIMIT, 1_000_000.0, "u1", None, stdout="", stderr=_AGY_LIMIT).resets_at is not None


def test_agy_classify_without_round_anchor_is_not_cached(monkeypatch):
    # Red if: cached even with empty started (no round anchor), so the next round gets an expired release time → relay reruns at once and hits the limit
    pool = _Tool()
    monkeypatch.setattr(PC, "call", pool)
    AD._classify(_AGY_LIMIT, None, "u1", None, stdout="", stderr=_AGY_LIMIT)
    n = len(pool.calls)
    AD._classify(_AGY_LIMIT, None, "u1", None, stdout="", stderr=_AGY_LIMIT)
    assert len(pool.calls) > n


def test_breaker_failure_count_decays_after_long_quiet(monkeypatch):
    # Red if: _down_n never decays, so the first failure days later jumps to the 120 s cap
    now = [1000.0]
    monkeypatch.setattr(PC, "_clock", lambda: now[0])
    monkeypatch.setattr(PC, "_down_until", 0.0)
    monkeypatch.setattr(PC, "call", Calls(exc=PC.PoolUnreachable("down")))
    for i in range(6):
        now[0] = PC._down_until + 0.1
        PC.judge_text(f"x{i}", "any")
    now[0] += 86_400
    PC.judge_text("much later", "any")
    assert PC._down_until - now[0] == pytest.approx(PC.DOWN_HOLD_S)


def test_breaker_failure_while_already_open_does_not_extend(monkeypatch):
    # Red if: in-flight concurrent calls failing after the breaker opened double it again → one outage goes 20→120 s and keeps extending
    now = [1000.0]
    monkeypatch.setattr(PC, "_clock", lambda: now[0])
    monkeypatch.setattr(PC, "_down_until", 0.0)
    PC._trip()
    until, n = PC._down_until, PC._down_n
    PC._trip()
    PC._trip()
    assert PC._down_until == until and PC._down_n == n


def test_settled_hit_refreshes_entry_against_eviction():
    # Red if: FIFO eviction without refresh on hit pushes a sleeping limit entry out after 64 newer ones → asking the pool every beat again
    PC.settled(("sleeper",), lambda: "v", lambda v: True)
    for i in range(PC.SETTLED_MAX - 1):
        PC.settled(("other", i), lambda: "x", lambda v: True)
    assert PC.settled(("sleeper",), lambda: "again", lambda v: True) == "v"      # hit and refreshed
    for i in range(PC.SETTLED_MAX - 1):
        PC.settled(("more", i), lambda: "x", lambda v: True)
    assert PC.settled(("sleeper",), lambda: "again", lambda v: True) == "v"
