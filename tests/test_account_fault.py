# -*- coding: utf-8 -*-
"""Broken account / engine != stuck backlog item. Scenario: an organization enabled the API Credits benefit, Codex returned
`invalid_request_error` + `codex_byok_restricted_by_api_credit_promo`, relay judged it a permanent error -> self-heal judged it a human issue -> dozens of items stopped overnight.

Locks: (1) account-level failure words (revoked / org restriction / 401 / no credit) belong to the account: relay reports to the pool and resumes on another account; (2) no account available -> structured `fault`,
dispatch re-dispatches the same item on another account / engine, never parks it, never pushes per item to Alex; (3) same fault identity on 2 consecutive items -> circuit breaker (drain + one DM);
(4) replay of that night: 0 items parked, codex_a reported once, codex_b picked afterwards. Doc: docs/design/relay.md, "broken account".
Chinese strings below are dispatch / relay output (pushes to Alex, session block notes) and stay Chinese by design.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from gideon.agents import acctfault as AF
from gideon.agents import codex as CX
from gideon.dev import codexdev as CXD
from gideon.dev import dispatch as D
from gideon.dev import quota as Q
from gideon.dev import relay as R
from tests.test_codex_dev import TID, FakeAuth, SimpleCodex
from tests.test_dispatch import SIDS, FakeGit, env  # fixture reuse (temp repo root + fake claude)

#: Verbatim turn.failed text from the first-round run-000.json of the incident run (server state dir relay/6f13b771.../run-000.json)
BYOK = ('{"type":"error","error":{"message":"This organization cannot be used for Codex usage because it is enrolled in '
        'the monthly API Credits benefit with ChatGPT subscriptions. To enable Codex usage, an Organization Owner must '
        'cancel the benefit on https://platform.openai.com/settings/organization/billing/overview.","type":'
        '"invalid_request_error","param":null,"code":"codex_byok_restricted_by_api_credit_promo"},"status":400}')
REVOKED = 'unexpected status 401 Unauthorized: {"error":{"code":"token_revoked","message":"Encountered invalidated oauth token"}}'


# ---------------- (1) vocabulary ----------------

@pytest.mark.parametrize("text,want", [
    (BYOK, AF.AUTH),
    (REVOKED, AF.AUTH),
    # replay difference: with family=any the pool classes "over quota / no money" as quota_exhausted (needs a top-up, never resets on schedule) → AUTH (old local word list: LIMITED)
    ("insufficient_quota: You exceeded your current quota", AF.AUTH),
    ("You've hit your usage limit. try again at 10:00 PM", AF.LIMITED),
    ("Your credit balance is too low to access the API", AF.AUTH),               # never resets on schedule: waiting just spins
    ("invalid_request_error: maximum context length is 400000 tokens", ""),      # too long on any account too: not the account's fault
    ("stream disconnected before completion", ""),
])
def test_account_fault_words(text, want):
    # Fails if: the vocabulary misses the org restriction / revocation (stopping items as permanent errors again), or treats overlong context / stream drops as a broken account (penalizing a good account with a 6h cooldown)
    assert AF.account_fault(text) == want


def test_real_12_10_failure_is_auth_not_fatal():
    # Fails if: codex session state still treats invalid_request_error via FATAL_RE as a permanent error (relay blocks directly, no pool report, no account switch)
    assert CX.classify(BYOK) == "auth" and CX.classify(REVOKED) == "auth"
    assert CXD._classify(BYOK, None, None, "u").state == Q.AUTH
    assert CXD._classify("invalid_request_error: maximum context length exceeded", None, None, "u").state == Q.FATAL


def test_plain_ask_names_what_alex_does():
    # Red if: the breaker DM only says "account broken" without what the owner must do (org benefit / log in again)
    # plain wording uses the `fix` from the pool's classify_text (replayed real reply); an org restriction says 「组织」 (owner changes settings), revoked says 「凭据失效」
    assert "benefit" in AF.plain_ask(BYOK) and "凭据失效" in AF.plain_ask(REVOKED)
    assert AF.plain_ask("") == AF._GENERIC_ASK and AF.plain_ask("insufficient_quota")


# ---------------- (2) relay: switch account / none available -> structured fault ----------------

class Pool:
    """Account-pool stand-in (shared by several sessions): auth_failed cools forever; pick skips cooled accounts in order."""

    def __init__(self, order=("codex_a", "codex_b")):
        self.order, self.cool, self.reports, self.picks = list(order), set(), [], []


class PoolAuth(FakeAuth):
    def __init__(self, home: Path, pool: Pool):
        super().__init__(home)
        self.pool, self._fp = pool, "fp"

    def pick(self):
        self.calls.append("pick")
        for a in self.pool.order:
            if a not in self.pool.cool:
                self.account = a
                self.pool.picks.append(a)
                return {"CODEX_HOME": str(self.home)}
        self.account = ""
        return None

    def auth_failed(self):
        self.pool.reports.append(("auth_failed", self.account))
        self.pool.cool.add(self.account)

    def limited(self, until, reason=""):
        self.pool.reports.append(("limited", self.account))
        self.pool.cool.add(self.account)

    def next_free_at(self):
        return time.time() if any(a not in self.pool.cool for a in self.pool.order) else None


class AccountCodex(SimpleCodex):
    """Session state depends on the account used in the latest round: bad account -> that FATAL text; good account -> normal end (uuid changed = progress)."""

    def __init__(self, home: Path, auth: PoolAuth, bad=("codex_a",)):
        super().__init__(home, None)
        self.auth, self.bad, self.ran = auth, set(bad), []

    def state(self, sf, run_out=None):
        acct = self.ran[-1] if self.ran else self.auth.account
        if acct in self.bad:
            return Q.SessionState(Q.FATAL, detail=BYOK[-300:], uuid="u0")
        return Q.SessionState(Q.ENDED, detail="", uuid=f"u{len(self.ran)}")


def _relay(tmp_path, sid, auth, codex):
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    return R.Relay(session_id=sid, cwd=wt, config_dir=tmp_path, codex=codex, auth=auth, sleep=lambda s: None)


def _fake_round(codex_of):
    def run(argv, prompt, env, cwd, out_path, timeout, popen=None):
        cx = codex_of()
        cx.ran.append(cx.auth.account)
        out_path.write_text(json.dumps({"type": "turn.completed"}) + "\n")
        return 0
    return run


def test_relay_reports_bad_account_and_switches(tmp_path, monkeypatch):
    # Fails if: a FATAL with org-restriction words still blocks as "permanent error" / no pool report / no resume on codex_b
    pool = Pool()
    auth = PoolAuth(tmp_path / "h", pool)
    auth.pick()                                                        # account picked by dispatch in round one
    cx = AccountCodex(tmp_path / "h", auth)
    monkeypatch.setattr(CXD, "run_round", _fake_round(lambda: cx))
    rl = _relay(tmp_path, "af-1", auth, cx)
    assert rl.step() is None                                           # resumed one more round on another account, not blocked
    assert pool.reports == [("auth_failed", "codex_a")] and cx.ran == ["codex_b"]
    assert R.marker(rl.sdir) is None and rl.fault is None


def test_relay_no_other_account_blocks_with_structured_fault(tmp_path, monkeypatch):
    # Fails if: no account available still writes "permanent error, needs a human" / leaves no structured fault (dispatch cannot tell it is an account issue and parks + pushes Alex)
    pool = Pool(order=("codex_a",))
    auth = PoolAuth(tmp_path / "h", pool)
    auth.pick()
    cx = AccountCodex(tmp_path / "h", auth)
    monkeypatch.setattr(CXD, "run_round", _fake_round(lambda: cx))
    rl = _relay(tmp_path, "af-2", auth, cx)
    assert rl.step() == "blocked: auth"
    assert rl.fault == {"engine": "codex", "account": "codex_a", "account_id": "codex_a", "kind": "auth",
                        "detail": BYOK[-300:]}
    kind, note = R.marker(rl.sdir)
    assert kind == R.BLOCKED and R.ACCOUNT_TAG in note and "永久错误" not in note
    assert pool.reports == [("auth_failed", "codex_a")]


# ---------------- (3) dispatch: re-dispatch on another engine, never park; circuit breaker ----------------

def _fault(account="codex_a"):
    return {"engine": "codex", "account": account, "kind": "auth", "detail": BYOK[-300:]}


def _scripted(d, script):
    """Replace `_session` with a script returning results per item id (rest of dispatch runs for real); record each extra prompt."""
    seen = []

    def session(it, agent, *, wt, ops, extra="", skip=frozenset()):
        seen.append((it.id, extra))
        res = script(it.id, len([s for s in seen if s[0] == it.id]))
        return D.Outcome(it.id, res[0], res[1], SIDS[0], fault=res[2] if len(res) > 2 else None)
    d._session = session
    return seen


def test_account_fault_redispatches_same_item_without_park(env):
    # Fails if: an item with a broken account is parked + pushed to Alex / not re-dispatched / the re-dispatch prompt does not say it is an account issue
    it = env.bl.add("keep going even if the account is broken", auto=True)
    d = env.dispatcher(FakeGit(), notify=True)
    seen = _scripted(d, lambda iid, n: (D.BLOCKED, "blocked: auth", _fault()) if n == 1 else (D.VERIFIED, "ok"))
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and len(seen) == 2 and "Resume on a new account" in seen[1][1]
    assert D.parked_ids() == set() and not D.drained()
    assert [t for t, _ in env.pushed] == ["Gideon 派活:都做完了"], env.pushed      # only the end-of-run summary, no "stuck" push
    ev = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines()]
    assert not any(e.get("event") in ("heal_decision", "notify_human") for e in ev)
    assert [e["account"] for e in ev if e.get("event") == "account_fault"] == ["codex_a"]


def test_same_account_fault_two_items_trips_breaker_once(env):
    # Fails if: keeps dispatching the next item while the account stays broken (burning items) / pushes per item / does not stop / DM omits which account and what to do / parks items
    ids = [env.bl.add(f"item {c}", priority=f"P{n}", auto=True).id for n, c in enumerate("ABCD")]
    d = env.dispatcher(FakeGit(), notify=True)
    seen = _scripted(d, lambda iid, n: (D.BLOCKED, "blocked: auth", _fault()))
    outs = d.run(max_items=10)
    assert [o.item for o in outs] == ids[:2] and all(o.result == D.DEFERRED for o in outs), outs
    assert len([s for s in seen if s[0] == ids[0]]) == D.ACCOUNT_RETRY_MAX       # first item uses up its account-switch retries
    assert len([s for s in seen if s[0] == ids[1]]) == D.ACCOUNT_RETRY_MAX       # second item also gets the full retries (the spare account may have recovered)
    assert D.drained() and D.BREAKER_NOTE in (D.state_dir() / D.DRAIN).read_text()
    assert len(env.pushed) == 1, env.pushed
    head, body = env.pushed[0]
    assert "codex_a" in head and "派活已暂停" in head and "benefit" in body and "恢复派活" in body
    assert D.parked_ids() == set() and all(env.bl.get(i).status == "open" for i in ids)


def test_same_heal_fault_on_consecutive_items_is_one_breaker_message(env):
    # Fails if: the same unrecognized fault across several items pushes Alex per item until "3 consecutive failures"
    ids = [env.bl.add(f"item {c}", priority=f"P{n}", auto=True).id for n, c in enumerate("ABCD")]
    d = env.dispatcher(FakeGit(), notify=True)
    _scripted(d, lambda iid, n: (D.BLOCKED, "blocked: 某个认不出的环境故障;未 done:排期状态是 open,不是 done"))
    outs = d.run(max_items=10)
    assert [o.item for o in outs] == ids[:2] and D.drained()
    assert len(env.pushed) == 2, env.pushed                     # first item reported normally; from the second on only one breaker DM
    assert "连着 2 单卡在同一处" in env.pushed[1][0]


def test_breaker_only_on_consecutive_items(env):
    # Fails if: an item finishing in between still trips the "same fault" breaker (treating a one-off as persistent)
    ids = [env.bl.add(f"item {c}", priority=f"P{n}", auto=True).id for n, c in enumerate("ABC")]
    d = env.dispatcher(FakeGit(), notify=True)
    _scripted(d, lambda iid, n: (D.VERIFIED, "ok") if iid == ids[1] else
              (D.BLOCKED, "blocked: 某个认不出的环境故障;未 done:排期状态是 open,不是 done"))
    outs = d.run(max_items=10)
    assert [o.item for o in outs] == ids and not D.drained()


# ---------------- (4) replay of the incident night ----------------

def test_replay_12_10_night_zero_parked_and_alex_reported_once(tmp_path, monkeypatch):
    # Fails if: replaying that night (each item first picks codex_a -> org restriction) still blocks an item / reports codex_a more than once /
    #           still picks codex_a after reporting it
    pool = Pool()
    cur = {}
    monkeypatch.setattr(CXD, "run_round", _fake_round(lambda: cur["cx"]))
    blocked = 0
    for n in range(37):
        auth = PoolAuth(tmp_path / f"h{n}", pool)
        auth.pick()                                                    # dispatch first-round pick (that night it was always codex_a)
        cx = cur["cx"] = AccountCodex(tmp_path / f"h{n}", auth)
        if auth.account == "codex_a":
            cx.ran.append("codex_a")                                # first round ran on the bad account and failed
        rl = _relay(tmp_path, f"replay-{n:02d}", auth, cx)
        why = rl.step()
        blocked += bool(why and why.startswith(R.BLOCKED))
    assert blocked == 0
    assert pool.reports == [("auth_failed", "codex_a")]
    assert pool.picks.count("codex_a") == 1 and set(pool.picks[1:]) == {"codex_b"}


# ---------------- (5) a broken paid slot (API key) must be reported too: the account actually picked was `codex-api:codex_a` ----------------

def test_paid_key_auth_failure_is_reported_then_subscription_picked(tmp_path):
    # Red if: an auth failure of a paid slot (key) is not reported to the pool (the bad key keeps being picked); or the report does not carry the account id / key fingerprint the pool gave
    from gideon.agents import poolcodex as PX
    reports, bad = [], set()
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "auth.json").write_text("{}")

    def fake_pick(caller, *, allow_paid=True, avoid=(), machine=None):
        if "key" not in bad:                          # the expiring-credit key ranks before subscription accounts (pool credit.promoted)
            return PX.Pick(PX.CHOICE, account="codex-api:codex_a", name="codex_a", tier="paid", key_sha="abcd1234",
                           env={"CODEX_API_KEY": "sk-test", "CODEX_HOME": str(tmp_path / "api")})
        return PX.Pick(PX.CHOICE, account="codex:codex_b", name="codex_b", tier="subscription",
                       env={"CODEX_HOME": str(tmp_path / "t")})

    def fake_report(account, outcome, **kw):
        reports.append((account, outcome, kw.get("key_sha", "")))
        if account == "codex-api:codex_a" and outcome == "auth_failed":
            bad.add("key")
        return True
    a = CXD.CodexSessionAuth(tmp_path / "home", pick_fn=fake_pick, report_fn=fake_report)
    assert "CODEX_API_KEY" in a.pick() and a.account == "codex_a"
    a.auth_failed()
    assert reports == [("codex-api:codex_a", "auth_failed", "abcd1234")]
    a.pick()
    assert a.account == "codex_b"


# ---------------- (6) dev-review round 1 ----------------

def test_account_fault_respects_human_status_change(env):
    # Fails if: a human dropped the item while the session ran, but the account-fault branch reopens and re-dispatches it (overriding the human decision)
    it = env.bl.add("dropped while running", auto=True)
    d = env.dispatcher(FakeGit(), notify=True)

    def script(iid, n):
        env.bl.transition(iid, "drop", "not doing it")
        return (D.BLOCKED, "blocked: auth", _fault())
    seen = _scripted(d, script)
    d.run(it.id)
    assert len(seen) == 1 and env.bl.get(it.id).status == "dropped"


@pytest.mark.parametrize("case", ["ops", "foreign", "reopen_fails"])
def test_account_fault_not_applicable_goes_normal_path(env, monkeypatch, case):
    # Fails if: ops items are re-dispatched (write capability may run twice) / overreaching items bypass park to the main session / re-dispatch after failing to put back to open, reporting "put back"
    it = (env.bl.add("check HA", kind="ops", expert="gideon-ha", auto=True) if case == "ops"
          else env.bl.add("account broken", auto=True))
    d = env.dispatcher(FakeGit(), notify=True)

    def script(iid, n):
        if case == "foreign":
            d._last_kinds = (D.NO_OWNER,)
        if env.bl.get(iid).status == "open":
            env.bl.transition(iid, "start")                     # session started (sits in doing; closing must put it back to open)
        return (D.BLOCKED, "blocked: auth", _fault())
    seen = _scripted(d, script)
    if case == "reopen_fails":
        def broken(item_id, wt, why):
            raise OSError("backlog db not writable")
        monkeypatch.setattr(d, "_reopen", broken)
    d.run(it.id)
    assert len(seen) == (D.ACCOUNT_RETRY_MAX if case == "reopen_fails" else 1) and it.id in D.parked_ids()


def test_redispatch_avoids_the_engine_that_just_failed(env, monkeypatch):
    # Fails if: a local-login Claude account is broken (cannot be cooled), yet auto re-dispatch still picks Claude by quota even when codex is usable
    from gideon.dev import devengine as DE
    d = env.dispatcher(FakeGit(), engine=DE.AUTO)
    monkeypatch.setattr(d, "_pick_engine", lambda ops, skip=frozenset(): DE.Choice(DE.CLAUDE, "Claude has quota left"))
    monkeypatch.setattr(d, "codex_ready", lambda: (True, ""))
    monkeypatch.setattr(d, "agy_ready", lambda: (False, "test: no agy"))
    assert d.pick_engine(False).engine == DE.CLAUDE
    assert d.pick_engine(False, avoid=DE.CLAUDE).engine == DE.CODEX
    assert d.pick_engine(True, avoid=DE.CLAUDE).engine == DE.CLAUDE          # ops only goes to claude
    monkeypatch.setattr(d, "codex_ready", lambda: (False, "all accounts cooling"))
    assert d.pick_engine(False, avoid=DE.CLAUDE).engine == DE.CLAUDE


def test_breaker_streak_survives_across_ticks(env):
    # Fails if: with one item left, every tick re-exhausts retries and the breaker count only accumulates within one run, never reaching the threshold
    it = env.bl.add("the only item", auto=True)
    for n in range(2):
        d = env.dispatcher(FakeGit(), notify=True)
        _scripted(d, lambda iid, k: (D.BLOCKED, "blocked: auth", _fault()))
        D.set_drain(False)
        d.run(max_items=10)
    assert D.drained() and len(env.pushed) == 1 and "codex_a" in env.pushed[0][0]
    assert env.bl.get(it.id).status == "open" and D.parked_ids() == set()


def test_heal_breaker_keeps_distinct_numbers_apart(env):
    # Fails if: cross-item breaker reuses a digit-stripped fingerprint, so "authorize device A12" and "authorize device B34" count as the same fault and stop the whole queue
    ids = [env.bl.add(f"item {c}", priority=f"P{n}", auto=True).id for n, c in enumerate("ABC")]
    d = env.dispatcher(FakeGit(), notify=True)
    dev = {ids[0]: "A12", ids[1]: "B34", ids[2]: "C56"}
    _scripted(d, lambda iid, n: (D.BLOCKED, f"blocked: 需要 Alex 在设备 {dev[iid]} 上点授权"))
    outs = d.run(max_items=10)
    assert not D.drained() and not any("派活已暂停" in t for t, _ in env.pushed), env.pushed
    assert len(outs) == 3


def test_heal_breaker_text_says_items_are_parked(env):
    # Fails if: on a human-issue breaker the first two items are already parked, but the DM says "put back in queue" and only asks to resume dispatch (those two would never be dispatched)
    [env.bl.add(f"item {c}", priority=f"P{n}", auto=True) for n, c in enumerate("ABC")]
    d = env.dispatcher(FakeGit(), notify=True)
    _scripted(d, lambda iid, n: (D.BLOCKED, "blocked: 某个认不出的环境故障;未 done:排期状态是 open,不是 done"))
    d.run(max_items=10)
    body = env.pushed[-1][1]
    assert "park" in body and "backlog reopen" in body and "放回队列" not in body


def test_claude_first_run_auth_failure_reports_and_leaves_fault(tmp_path):
    # Fails if: Claude exits on a revoked token before writing a session file in round one -> parked as "session did not start", no pool report, no switch
    calls = []

    class Auth:
        account = "claude_all"

        def auth_failed(self):
            calls.append("auth_failed")

        def limited(self, until, reason=""):
            calls.append("limited")
    rl = R.Relay(session_id="af-claude-1", cwd=tmp_path, config_dir=tmp_path, auth=Auth(), sleep=lambda s: None)
    rl.sdir.mkdir(parents=True, exist_ok=True)
    (rl.sdir / "run-000.json").write_text(json.dumps({"is_error": True, "result": "API Error: 401 OAuth token revoked"}))
    D.Dispatcher(root=tmp_path)._first_run_fault(rl, 1)
    assert calls == ["auth_failed"] and rl.fault["engine"] == "claude" and rl.fault["account"] == "claude_all"
    rl2 = R.Relay(session_id="af-claude-2", cwd=tmp_path, config_dir=tmp_path, auth=Auth(), sleep=lambda s: None)
    rl2.sdir.mkdir(parents=True, exist_ok=True)
    (rl2.sdir / "run-000.json").write_text(json.dumps({"is_error": True, "result": "spawn ENOENT"}))
    D.Dispatcher(root=tmp_path)._first_run_fault(rl2, 1)
    assert rl2.fault is None and calls == ["auth_failed"]                 # not an account issue: still "session did not start"


def test_claude_first_run_auth_failure_is_not_parked_end_to_end(env, monkeypatch):
    # Fails if: _drive ignores account faults in first-round output on the "session did not start" branch -> item parked and pushed to Alex
    it = env.bl.add("Claude account revoked", auto=True)
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS)

    def first_run(rl, prompt, cwd):
        rl.sdir.mkdir(parents=True, exist_ok=True)
        (rl.sdir / "run-000.json").write_text(json.dumps({"is_error": True, "result": "API Error: 401 token_revoked"}))
        return 1
    monkeypatch.setattr(d, "_first_run", first_run)
    [out] = d.run(it.id)
    assert out.result == D.DEFERRED and R.ACCOUNT_TAG in out.detail, out
    assert D.parked_ids() == set() and env.bl.get(it.id).status == "open"


# ---------------- (7) dev-review round 2 ----------------

def test_account_sig_keeps_paid_key_and_subscription_apart():
    # Fails if: breaker identity uses the display name, so paid key `codex-api:codex_a` and subscription `codex:codex_a` each failing once trips the breaker
    a = D.account_sig({"engine": "codex", "account": "codex_a", "account_id": "codex-api:codex_a", "kind": "auth"})
    b = D.account_sig({"engine": "codex", "account": "codex_a", "account_id": "codex:codex_a", "kind": "auth"})
    assert a != b and "codex-api:codex_a" in a


def test_avoid_codex_stays_when_claude_has_no_account(env, monkeypatch):
    # Fails if: avoiding Codex unconditionally falls back to Claude; with all Claude accounts cooling, re-dispatch sleeps holding the lock
    from gideon.dev import devengine as DE

    class NoClaude:
        def pick(self):
            return None
    d = env.dispatcher(FakeGit(), engine=DE.AUTO, auth=NoClaude())
    monkeypatch.setattr(d, "_pick_engine", lambda ops, skip=frozenset(): DE.Choice(DE.CODEX, "no Claude account available → codex"))
    monkeypatch.setattr(d, "agy_ready", lambda: (False, "test: no agy"))
    assert d.pick_engine(False, avoid=DE.CODEX).engine == DE.CODEX
    monkeypatch.setattr(d, "agy_ready", lambda: (True, ""))       # agy usable: avoiding codex tries agy first (⛔ straight to claude)
    assert d.pick_engine(False, avoid=DE.CODEX).engine == DE.AGY
    assert d.pick_engine(False, skip=frozenset({DE.AGY}), avoid=DE.CODEX).engine == DE.CODEX   # agy already hit its quota on this item


@pytest.mark.parametrize("rc,payload,want", [
    (0, {"is_error": True, "result": "You've hit your session limit · resets 3pm"}, "limited"),
    (1, {"is_error": True, "result": "API Error: 403 Attention Required! | Cloudflare cf-ray 1"}, None),
    (0, {"is_error": False, "result": "x" * 2000 + " 401 unauthorized is mentioned in the body"}, None),
])
def test_claude_first_run_fault_uses_pool_words(tmp_path, rc, payload, want):
    # Fails if: an rc=0 is_error rate limit is parked as task failure / session limit not recognized / Cloudflare treated as broken account / a 401 in long body text blames the account
    rl = R.Relay(session_id=f"af-cl-{rc}-{want}", cwd=tmp_path, config_dir=tmp_path, sleep=lambda s: None)
    rl.sdir.mkdir(parents=True, exist_ok=True)
    (rl.sdir / "run-000.json").write_text(json.dumps(payload))
    D.Dispatcher(root=tmp_path)._first_run_fault(rl, rc)
    assert (rl.fault or {}).get("kind") == want


def test_claude_first_run_pool_down_is_not_a_fault(tmp_path, monkeypatch):
    # Red if: an unreachable pool verdict (unknown, truthy) is treated as an account fault (cooldown / switch), or a local word list is used to detect session limit;
    # unreachable leaves only one account_fault_unknown event, the first round is passed up unchanged (⛔ rl.fault not set)
    from gideon.agents import poolclient as PC
    monkeypatch.setattr(PC, "call", lambda *a, **k: (_ for _ in ()).throw(PC.PoolUnreachable("down")))
    rl = R.Relay(session_id="af-cl-down", cwd=tmp_path, config_dir=tmp_path, sleep=lambda s: None)
    rl.sdir.mkdir(parents=True, exist_ok=True)
    (rl.sdir / "run-000.json").write_text(json.dumps({"is_error": True, "result": "You've hit your session limit · resets 3pm"}))
    D.Dispatcher(root=tmp_path)._first_run_fault(rl, 1)
    assert rl.fault is None or not rl.fault
    assert "account_fault_unknown" in (rl.sdir / "events.jsonl").read_text(encoding="utf-8")


def test_relay_no_progress_on_account_fault_reports_and_leaves_fault(tmp_path, monkeypatch):
    # Fails if: every account-switch resume hits an auth failure before writing a session -> blocked as "no progress", the account never reported, fault empty, dispatch parks
    monkeypatch.setattr(CXD, "run_round", lambda *a, **k: 0)
    reports = []

    class Flaky(FakeAuth):
        _fp = "0"

        def pick(self):
            self.account = "codex_b"
            return {"CODEX_HOME": str(self.home)}

        def auth_failed(self):
            reports.append(self.account)
            self._fp = str(int(self._fp) + 1)         # the source "rotates the token" each time: relay should resume each time
    auth = Flaky(tmp_path / "h")
    auth.pick()
    cx = SimpleCodex(tmp_path / "h", Q.SessionState(Q.AUTH, detail=REVOKED, uuid="same"))
    rl = _relay(tmp_path, "af-np", auth, cx)
    why = None
    for _ in range(10):
        why = rl.step()
        if why:
            break
    assert why == "blocked: auth" and rl.fault and rl.fault["account"] == "codex_b", (why, rl.fault)
    assert R.ACCOUNT_TAG in R.marker(rl.sdir)[1] and len(reports) >= 1


def test_heal_sig_keeps_urls_apart_but_ignores_own_worktree(tmp_path):
    # Fails if: cross-item breaker strips all paths / URLs (two links needing separate authorization count as one blocker); or includes this item's worktree path in the identity (same fault not recognized)
    from gideon.dev import selfheal as SH
    dec = SH.Decision("human", SH.HUMAN, "需要 Alex", fid="x:human:1")
    a = D.heal_sig(dec, "bl-aaaa", "授权 https://example.com/dev/a")
    b = D.heal_sig(dec, "bl-bbbb", "授权 https://example.com/dev/b")
    assert a != b
    t = "blocked: fatal api error;未 done(worktree 留着:{})"
    assert D.heal_sig(dec, "bl-aaaa", t.format(D.worktree_dir("bl-aaaa"))) == \
        D.heal_sig(dec, "bl-bbbb", t.format(D.worktree_dir("bl-bbbb")))
