# -*- coding: utf-8 -*-
"""A Cloudflare 403 "Attention Required" is not an authentication failure.

Replays a real session record (tests/fixtures/cf_403_1113.ndjson: the CLI marks it
error=authentication_failed, apiErrorStatus=403, body "Failed to authenticate. API Error: 403 Attention Required! |
Cloudflare"). Old behavior: relay classified AUTH -> both accounts cooled down 6h -> blocked -> self-heal classified human -> pushed to the owner.
Now: classified TRANSIENT, no account cooldown; relay backs off 5 / 15 minutes and resumes; still blocked -> written as blocked (with a fixed tag); self-heal backs off and re-dispatches,
persistent failures go to the main session (handoff: backlog note); never pushed to the owner.
Blocked-reason strings in the test data are Chinese because they mirror text produced by the dispatch / selfheal modules.
"""
from __future__ import annotations

import json
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gideon.agents.claude import classify_failure
from gideon.dev import dispatch as D
from gideon.dev import quota as Q
from gideon.dev import relay as R
from gideon.dev import selfheal as SH
from tests import test_dispatch as TD
from tests.test_dispatch import SIDS, FakeGit, item_file
from tests.test_dispatch_server import RSID, Clock, auth, relay_with
from tests.test_relay import rec_user

env = TD.env

FIX = Path(__file__).parent / "fixtures" / "cf_403_1113.ndjson"
CF_RECS = [json.loads(x) for x in FIX.read_text(encoding="utf-8").splitlines() if x.strip()]
CF_TEXT = "Failed to authenticate. API Error: 403 Attention Required! | Cloudflare"
END = {"type": "assistant", "uuid": "a-ok", "timestamp": "2026-11-13T10:40:00Z",
       "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}


def cf_rec(uuid: str) -> dict:
    return dict(CF_RECS[0], uuid=uuid)


def write_rsession(cfg: Path, recs: list[dict]) -> Path:
    d = cfg / "projects" / "-tmp-x"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{RSID}.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


def env_claude(tmp_path: Path, cfg: Path, plan: list) -> tuple[str, Path]:
    """Fake claude (like test_dispatch_server.env_claude, but plan via json.loads: the replay record contains true / null)."""
    exe, log = tmp_path / "fake-claude", tmp_path / "claude-calls.jsonl"
    exe.write_text(f"""#!/usr/bin/env python3
import json, os, sys, pathlib
log = pathlib.Path({str(log)!r})
n = len(log.read_text().splitlines()) if log.exists() else 0
with log.open('a') as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")}}) + '\\n')
plan = json.loads({json.dumps(plan)!r})
sess = next(pathlib.Path({str(cfg)!r}).glob('projects/*/{RSID}.jsonl'))
with sess.open('a') as f:
    for r in plan[min(n, len(plan) - 1)]:
        f.write(json.dumps(r) + '\\n')
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe), log


# ---------- classification ----------

def test_replayed_1113_records_are_transient_not_auth():
    # Fails if: quota.classify_record doesn't recognize Cloudflare first (error=authentication_failed goes to AUTH first)
    assert len(CF_RECS) == 2
    for r in CF_RECS:
        assert r["error"] == "authentication_failed" and r["apiErrorStatus"] == 403      # the fixture is the original record verbatim
        st = Q.classify_record(r)
        assert st.state == Q.TRANSIENT and "Cloudflare" in st.detail


@pytest.mark.parametrize("text", [
    CF_TEXT,
    "<html><title>Attention Required! | Cloudflare</title> ... Cloudflare Ray ID: 8f00aa11bb22cc33",
    "Sorry, you have been blocked",
])
def test_cloudflare_pages_classified_transient_in_runner(text):
    # Red if: claude.classify_failure doesn't recognize Cloudflare first → "auth" → runner / ask cool the account down 6h
    # (the criterion is the pool's classify_text; real replies replayed in tests/fixtures/pool_classify_replay.json)
    assert Q.is_cloudflare(text)
    assert classify_failure(text) == "transient"


def test_bare_cf_ray_line_is_not_an_account_fault():
    # replay difference: a lone "403 Forbidden cf-ray: …" line (no Cloudflare wording / HTML page) is not recognized by the pool → "failed" (the old local fallback judged it transient).
    # Red if: this line is treated as auth / rate_limited (account cooled 6h); failed is only noted in ask / runner, no cooldown, same effect as transient
    assert classify_failure("403 Forbidden cf-ray: 8f00aa11bb22cc33-YVR") == "failed"


@pytest.mark.parametrize("text", [
    "Failed to authenticate. API Error: 401 Invalid bearer token",
    "Not logged in · Please run /login",
])
def test_real_auth_failures_still_auth(text):
    # Fails if: the Cloudflare criterion is too broad and swallows real auth failures as transient (a broken account would retry forever)
    assert not Q.is_cloudflare(text)
    assert classify_failure(text) == "auth"
    rec = {"type": "assistant", "uuid": "x", "isApiErrorMessage": True, "apiErrorStatus": 401,
           "error": "authentication_failed", "message": {"content": [{"type": "text", "text": text}]}}
    assert Q.classify_record(rec).state == Q.AUTH


# ---------- relay: back off and resume, no account cooldown ----------

def test_relay_backs_off_and_resumes_without_cooling_accounts(tmp_path, fakepool):
    # The replayed first run stops at the CF record with rc 1: resume after 5 minutes, blocked again -> resume after 15 minutes, third time OK.
    # Red if: the AUTH branch is taken (auth_failed cooldown / auth_switch) / backoff isn't 5, 15 minutes / blocked after one resume
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_rsession(cfg, [rec_user(), cf_rec("cf0")])
    exe, log = env_claude(tmp_path, cfg, [[cf_rec("cf1")], [END]])
    a = auth(fakepool, ck)
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    t0 = ck.t
    assert r.step() is None
    assert ck.t - t0 >= 300 and r.cf_n == 1
    t1 = ck.t
    assert r.step() is None
    assert ck.t - t1 >= 900
    assert r.cf_n == 0                                               # reset once healthy
    assert fakepool.limits == [] and not fakepool.cool                  # no rate limit / auth failure reported to the pool: neither account cooled down
    ev = (R.session_dir(RSID) / "events.jsonl").read_text()
    assert "auth_switch" not in ev and "marker_blocked" not in ev and ev.count("cloudflare_wait") == 2
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(calls) == 2 and all(c["token"] for c in calls)


def test_relay_blocks_with_cloudflare_tag_after_backoffs_exhausted(tmp_path, fakepool):
    # Still blocked after 5 / 15-minute backoffs -> blocked, with the fixed tag in the reason (self-heal recognizes it); accounts still not cooled down.
    # Red if: infinite backoff without escalation / blocked reason lacks CF_BLOCK_TAG (self-heal can't recognize it -> pushes the owner) / accounts cooled down
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_rsession(cfg, [rec_user(), cf_rec("cf0")])
    exe, _ = env_claude(tmp_path, cfg, [[cf_rec(f"cf{i}")] for i in range(1, 6)])
    a = auth(fakepool, ck)
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    why = None
    for _ in range(6):
        why = r.step()
        if why:
            break
    assert why.startswith(f"blocked: {Q.CF_BLOCK_TAG}")
    assert R.marker(R.session_dir(RSID))[0] == R.BLOCKED
    assert a.pick() is not None and a.account == "claude_all"        # the preferred account is still usable
    assert SH.is_cloudflare_block(why)


# ---------- self-heal: back off and re-dispatch, persistent -> main session, never the owner ----------

@pytest.fixture
def led(tmp_path):
    t = [datetime(2026, 11, 13, 10, 17, tzinfo=timezone.utc)]
    lg = SH.Ledger(tmp_path / "d", lambda: t[0])
    return lg


def test_decide_cloudflare_backs_off_then_hands_off_never_human(led):
    # Fails if: Cloudflare goes through classify ("needs a human" / unrecognized -> HUMAN) / backoff isn't 5, 15 / persistent failure pushes the owner (human)
    text = f"blocked: {Q.CF_BLOCK_TAG}: still blocked after 2 backoff retries (不是号的问题,稍后重试):{CF_TEXT};核验没过:排期没 done"
    a = SH.decide("bl-cf", text, led)
    assert a.action == "retry_later" and "5 分钟" in a.note
    b = SH.decide("bl-cf", text.replace("2 次", "3 次"), led)       # changed numbers in the text are still the same fault
    assert b.action == "retry_later" and "15 分钟" in b.note and b.fid == a.fid
    c = SH.decide("bl-cf", text, led)
    assert c.action == "handoff" and c.kind == SH.TRANSIENT
    assert SH.decide("bl-cf", text, led).action == "handoff"


def test_decide_old_style_auth_marker_with_cloudflare_text_not_human(led):
    # A blocker containing only the Cloudflare page text (no new tag, e.g. the marker text spliced into verification text elsewhere) doesn't push the owner either.
    # Fails if: is_cloudflare_block only recognizes the new tag
    text = "blocked: auth;认证失败,需要人处理:Failed to authenticate. API Error: 403 Attention Required! | Cloudflare"
    assert SH.decide("bl-old", text, led).action == "retry_later"


def _run_one(env, seq):
    it = env.bl.add("assistant bot Q&A", auto=True)
    env.set_plan(session=True, marker="done", item_file=item_file(env, it))
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0)
    seq_it = iter(seq)

    def verify(item_id, where=None, ops=False):
        return D.Verdict(D.BLOCKED, next(seq_it), [])
    d.verify = verify
    return it, d


def test_e2e_cloudflare_block_retries_then_hands_off_without_pushing_alex(env):
    # Fails if: _heal doesn't recognize handoff (falls to human, pushes the owner) / handoff leaves no backlog note / no retry scheduled during backoff
    text = f"blocked: {Q.CF_BLOCK_TAG}:退避重试 2 次仍被拦:{CF_TEXT}"
    it, d = _run_one(env, [text] * 3)
    for n in range(3):
        if n:
            D.retry_clear(it.id)                   # simulate the backoff expiring
            env.set_plan(session=True, marker="done", item_file=item_file(env, it))
        out = d.run(it.id)
        assert out[0].result == D.BLOCKED
    assert not any("要你看" in t for t, _ in env.pushed), env.pushed
    log = [e["text"] for e in env.bl.get(it.id).log]
    assert any(x.startswith("note") and "交主会话" in x for x in log), log
    assert it.id in D.parked_ids()                 # stays parked; visible among stuck items in dispatch status


# ---------- skip this round: re-dispatchable after an external reopen ----------

def test_skip_map_released_by_external_reopen(env):
    # The main session manually cleared the cooldown and reopened; within the same queue run next_item(skip=outcomes) still skipped it.
    # Fails if: skipped ignores the reopen count (dict also always skipped) / allowed without a reopen
    a = env.bl.add("the blocked one", priority="P1", auto=True)
    d = env.dispatcher(FakeGit(), sids=SIDS)
    gen = D.reopen_gen(env.bl.get(a.id))
    assert d.next_item(skip={a.id: gen}) is None                      # not reopened: not dispatched again this round
    assert d.next_item(skip={a.id}) is None                           # the old set shape still always skips
    env.bl.transition(a.id, "start")
    env.bl.transition(a.id, "block", "Cloudflare")
    env.bl.transition(a.id, "reopen", "main session: both accounts tested ok with claude -p, cooldown lifted, reopened")
    assert d.next_item(skip={a.id: gen}).id == a.id                   # reopened externally: can be dispatched again this round
    assert D.skipped(env.bl.get(a.id), {a.id}) is True


# ---------- review regressions (round 1) ----------

def test_cloudflare_marker_after_300_chars_still_recognised(tmp_path):
    # Fails if: detail is cut to the first 300 chars with the tag further back -> relay misses it and backs off forever as an ordinary transient
    rec = dict(CF_RECS[0], uuid="long", message={"content": [{"type": "text", "text": "x" * 400 + " " + CF_TEXT}]})
    st = Q.classify_record(rec)
    assert st.state == Q.TRANSIENT and Q.is_cloudflare(st.detail) and len(st.detail) <= 300


def test_interrupted_cloudflare_wait_does_not_use_up_a_retry(tmp_path, fakepool):
    # Red if: cf_n isn't decremented when someone else advancing the session interrupts the wait -> blocked after two interruptions without a real resume
    ck = Clock()
    cfg = tmp_path / "cfg"
    p = write_rsession(cfg, [rec_user(), cf_rec("cf0")])
    exe, log = env_claude(tmp_path, cfg, [[END]])
    a = auth(fakepool, ck)
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    orig = ck.sleep

    def sleep_and_someone_resumes(s):
        orig(s)
        with p.open("a") as f:
            f.write(json.dumps(cf_rec(f"other{len(ck.slept)}")) + "\n")
    r.sleep = sleep_and_someone_resumes
    for _ in range(3):
        assert r.step() is None
    assert r.cf_n == 0 and not log.exists()


@pytest.mark.parametrize("extra,want", [
    ("要 Alex 在手机上点确认", "human"),                       # the same blocker also has a real human task: report it, don't let CF swallow it
    ("", "retry_later"),
])
def test_cloudflare_does_not_swallow_other_real_blockers(led, extra, want):
    # Fails if: anything with Cloudflare returns early (real human tasks unreported) / the criterion for stripping CF clauses is too broad (a captcha on the page counted as a human task)
    page = "<title>Attention Required! | Cloudflare</title> please complete the captcha"
    text = f"blocked: {Q.CF_BLOCK_TAG}: still blocked after 2 backoff retries:{page}" + (f";{extra}" if extra else "")
    assert SH.decide("bl-x", text, led).action == want


def test_e2e_review_blockers_with_cloudflare_still_redispatch(led):
    # Fails if: the CF early return swallows unresolved review issues (problem kind review_blockers)
    d = SH.decide("bl-r", f"blocked: {Q.CF_BLOCK_TAG}:x", led, problem_kinds=("review_blockers",), head="h1")
    assert d.action == "redispatch" and d.kind == SH.REVIEW


def test_external_reopen_during_dispatch_is_redispatched_same_run(env):
    # Fails if: this round's skip uses the reopen count read back after dispatch (an external reopen during dispatch is swallowed) / a set skips always
    it = env.bl.add("the blocked one", priority="P1", auto=True)
    env.set_plan(session=True, marker="done", item_file=item_file(env, it))
    d = env.dispatcher(FakeGit(), notify=False, sids=SIDS, max_repairs=0)
    n = [0]

    def verify(item_id, where=None, ops=False):
        n[0] += 1
        if n[0] == 1:                               # the main session cleared the blocker and reopened during dispatch
            env.bl.transition(item_id, "reopen", "main session: both accounts tested ok, reopened")
            return D.Verdict(D.BLOCKED, "block:要 Alex 在手机上点确认", [])
        return D.Verdict(D.VERIFIED, "ok")
    d.verify = verify
    outs = d.run(max_items=3)
    assert [o.item for o in outs] == [it.id, it.id], outs
    assert outs[-1].result == D.VERIFIED


def test_cloudflare_failures_do_not_stop_queue_or_push(env):
    # Fails if: CF backoff / handoff counts toward consecutive failures -> queue stops after the 3rd and pushes "3 consecutive failures" to the owner
    ids = [env.bl.add(f"item {i}", priority="P1", auto=True).id for i in range(D.MAX_CONSECUTIVE_FAILS + 1)]
    env.set_plan(session=True, marker="done")
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0)
    d.verify = lambda item_id, where=None, ops=False: D.Verdict(D.BLOCKED, f"blocked: {Q.CF_BLOCK_TAG}:x", [])
    outs = d.run(max_items=10)
    assert sorted(o.item for o in outs) == sorted(ids)
    assert not any("队列已停" in t or "要你看" in t for t, _ in env.pushed), env.pushed


def test_own_retry_reopen_not_redispatched_in_same_run(env):
    # Self-heal's own backoff reopen isn't an external reopen: even after the backoff expires it isn't re-picked this round (left to the next tick).
    # Fails if: _reopen doesn't record its own reopen count (seen uses only the starting gen -> its own reopen looks external)
    a = env.bl.add("blocked first", priority="P0", auto=True)
    b = env.bl.add("the next one", priority="P1", auto=True)
    env.set_plan(session=True, marker="done")
    d = env.dispatcher(FakeGit(), notify=False, sids=SIDS, max_repairs=0)

    def verify(item_id, where=None, ops=False):
        if item_id == a.id:
            if env.bl.get(a.id).status == "open":      # the session itself started + blocked (only a self-heal backoff really reopens)
                env.bl.transition(a.id, "start")
                env.bl.transition(a.id, "block", "Cloudflare")
            return D.Verdict(D.BLOCKED, f"blocked: {Q.CF_BLOCK_TAG}:x", [])
        D.retry_clear(a.id)                          # by the time b finishes, a's backoff has expired
        return D.Verdict(D.VERIFIED, "ok")
    d.verify = verify
    outs = d.run(max_items=5)
    assert [o.item for o in outs] == [a.id, b.id], outs


# ---------- review regressions (round 2) ----------

def test_just_a_moment_page_with_captcha_still_backs_off(led):
    # Fails if: the CF-clause criterion differs from quota.CLOUDFLARE_RE (a captcha on a "Just a moment..." page pushed to the owner as a human task)
    text = "blocked: Just a moment... please complete the captcha to continue"
    assert SH.is_cloudflare_block(text)
    assert SH.decide("bl-jm", text, led).action == "retry_later"


def test_retry_reopen_failure_still_counts_as_queue_failure(env, monkeypatch):
    # Fails if: _edge marks before the backoff is really scheduled -> reopen failures turned into human tasks don't count as consecutive failures (masking a broken backlog store)
    ids = [env.bl.add(f"item {i}", priority="P1", auto=True).id for i in range(D.MAX_CONSECUTIVE_FAILS + 1)]
    env.set_plan(session=True, marker="done")
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0)
    d.verify = lambda item_id, where=None, ops=False: D.Verdict(D.BLOCKED, f"blocked: {Q.CF_BLOCK_TAG}:x", [])

    def broken(item_id, wt, why):
        raise OSError("cannot write the backlog DB")
    monkeypatch.setattr(d, "_reopen", broken)
    outs = d.run(max_items=10)
    # Consecutive failures still count and the queue stops: items with the same fault (backlog store unwritable) -> same-fault breaker stops first, else stop after N in a row
    assert len(outs) <= D.MAX_CONSECUTIVE_FAILS and len(outs) < len(ids), outs
    assert any("队列已停" in t or "派活已暂停" in t for t, _ in env.pushed), env.pushed


def test_ordinary_transient_retries_still_count_toward_queue_stop(env):
    # Fails if: non-Cloudflare backoffs are also treated as "egress network side" and not counted (queue doesn't stop when the environment is really broken)
    for i in range(D.MAX_CONSECUTIVE_FAILS + 1):
        env.bl.add(f"item {i}", priority="P1", auto=True)
    env.set_plan(session=True, marker="done")
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0)
    d.verify = lambda item_id, where=None, ops=False: D.Verdict(D.UNVERIFIED, "会话没起来 rc=-3 限流", [])
    assert len(d.run(max_items=10)) == D.MAX_CONSECUTIVE_FAILS


# ---------- review regressions (round 3) ----------

RELAY_NOTE = f"{Q.CF_BLOCK_TAG}:退避重试 2 次仍被拦(403 Attention Required,不是号的问题,稍后重试)"


def test_human_need_in_same_clause_as_cloudflare_is_still_reported(led):
    # Fails if: whole clauses containing Cloudflare are removed (a "需要 Alex 授权" (needs Alex's authorization) in the same clause is removed too -> silent backoff / handoff)
    assert SH.decide("bl-h", f"blocked: {RELAY_NOTE},同时需要 Alex 授权 Lark 权限", led).action == "human"
    assert SH.decide("bl-h2", f"blocked: {RELAY_NOTE};未 done:排期状态是 doing", led).action == "retry_later"


def test_cloudflare_beats_reset_after_a_different_fault(led):
    # Fails if: the CF fault ledger is cleared only on verified -> two blocks separated by another fault add up to "persistent" and hand off early
    cf = f"blocked: {RELAY_NOTE}"
    assert SH.decide("bl-b", cf, led).action == "retry_later"
    assert SH.decide("bl-b", cf, led).action == "retry_later"
    assert SH.decide("bl-b", "要 Alex 在手机上点确认", led).action == "human"     # another fault in between
    d = SH.decide("bl-b", cf, led)
    assert d.action == "retry_later" and "5 分钟" in d.note


def test_relay_cf_count_cleared_when_session_moved_on_externally(tmp_path, fakepool):
    # Red if: cf_n is cleared only after its own resume -> after an external advance, a new block reuses the old count (blocked early / skipped backoff tier)
    ck = Clock()
    cfg = tmp_path / "cfg"
    p = write_rsession(cfg, [rec_user(), END])
    exe, _ = env_claude(tmp_path, cfg, [[END]])
    a = auth(fakepool, ck)
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    r.cf_n = len(R.CF_WAIT_SEC)                    # the previous block used up its backoff
    assert r.step() is None and r.cf_n == 0        # the session was advanced by someone else to a normal end
    with p.open("a") as f:
        f.write(json.dumps(cf_rec("new-cf")) + "\n")
    t0 = ck.t
    assert r.step() is None                        # a new block starts from the first 5-minute tier, not straight to blocked
    assert R.marker(R.session_dir(RSID)) is None and 300 <= ck.t - t0 < 900


# ---------- unrecognized other causes / human tasks in parentheses aren't swallowed by Cloudflare ----------

def _cf_three_beats(led, item: str, text: str) -> list[str]:
    return [SH.decide(item, text, led).action for _ in range(3)]


@pytest.mark.parametrize("extra", [
    "git 失败:fatal: No space left on device",                 # git failure item assembled by dispatch
    "磁盘空间耗尽,写不了 worktree",                              # a cause written by the session itself that no regex recognizes
    "blocked: no account",                                     # another relay end reason
])
def test_unrecognised_other_cause_with_cloudflare_is_reported(led, extra):
    # Fails if: _other_causes drops unclassified -> backoff only, then a silent handoff after 3 ticks (a full disk swallowed)
    text = f"blocked: {RELAY_NOTE};{extra};未 done:排期状态是 doing,不是 done"
    acts = _cf_three_beats(led, "bl-disk", text)
    assert "handoff" not in acts and acts[0] == "human"


def test_unrecognised_cause_in_same_clause_as_relay_note_is_reported(led):
    # Fails if: an unrecognized cause written right after relay's fixed reason in the same clause is removed as page boilerplate
    assert SH.decide("bl-same", f"blocked: {RELAY_NOTE},另外磁盘空间耗尽", led).action == "human"


def test_human_need_inside_relay_note_parentheses_is_kept(led):
    # Fails if: the regex clearing relay's fixed reason removes the whole parenthesis ("需要 Alex 授权" inside is silently ignored)
    note = f"{Q.CF_BLOCK_TAG}: still blocked after 2 backoff retries ({Q.CF_BLOCK_WHY};另需要 Alex 授权 Lark 权限)"
    assert SH.decide("bl-paren", f"blocked: {note}", led).action == "human"
    note2 = f"{Q.CF_BLOCK_TAG}: still blocked after 2 backoff retries (需要 Alex 授权)"
    assert SH.decide("bl-paren2", f"blocked: {note2}", led).action == "human"


def test_real_dispatch_boilerplate_with_cloudflare_still_backs_off(led, tmp_path):
    # Fails if: dispatch's own "not done / dirty tree / not pushed / worktree kept" text counts as unrecognized causes -> blocks also push the owner
    text = (f"核验没过,修复 2 轮仍不过:blocked: {RELAY_NOTE};未 done:排期状态是 doing,不是 done;"
            f"工作树脏:工作树不干净: M src/x.py;未在 origin:有 2 个提交没推到 origin/main(worktree 留着:{tmp_path}/bl-cf)")
    assert _cf_three_beats(led, "bl-boil", text) == ["retry_later", "retry_later", "handoff"]


def test_relay_writes_the_reason_selfheal_strips():
    # Fails if: relay changes its fixed-reason wording and selfheal doesn't follow (leftover parentheses count as unrecognized) / someone hard-codes it again
    src = (Path(R.__file__)).read_text(encoding="utf-8")
    assert "({Q.CF_BLOCK_WHY})" in src
    assert SH._other_causes(f"blocked: {Q.CF_BLOCK_TAG}: still blocked after 2 backoff retries ({Q.CF_BLOCK_WHY})", ()) == []


def test_consequence_labels_match_dispatch_kind_label():
    # Fails if: dispatch.KIND_LABEL changes label text and selfheal no longer recognizes its own boilerplate (Cloudflare items all reported to the owner as unrecognized)
    labels = set(D.KIND_LABEL.values())
    assert set(SH.CONSEQ_LABELS) <= labels
    assert D.KIND_LABEL[D.GIT_ERROR] not in SH.CONSEQ_LABELS     # git failure is a real cause, never swallowed as boilerplate


# ---------- review regressions (round 1, follow-up) ----------

def test_human_need_inside_dispatch_boilerplate_clause_is_reported(led):
    # Fails if: a boilerplate clause (not done…) drops the whole clause -> "需要 Alex 授权" in the same clause silently backs off
    assert SH.decide("bl-cq", f"blocked: {RELAY_NOTE};未 done:需要 Alex 授权 Lark 权限", led).action == "human"


@pytest.mark.parametrize("text", [
    f"blocked: auth;认证失败,需要人处理:{CF_TEXT},No space left on device",       # hard error in the same clause as the block page
    f"blocked: {RELAY_NOTE}:{CF_TEXT},磁盘写不进去了",                              # Chinese left in the same clause as the block page
    f"blocked: {RELAY_NOTE};写 worktree 超时:No space left on device",              # hard error next to a transient word
])
def test_unknown_fault_in_same_clause_as_cloudflare_page_is_reported(led, text):
    # Fails if: anything unrecognized in a block-page clause is dropped as page boilerplate -> disk failures silently back off
    assert SH.decide("bl-pg", text, led).action == "human"


# ---------- review regressions (round 2, follow-up) ----------

def test_unknown_fault_next_to_transient_word_is_not_silently_handed_off(led):
    # Fails if: a clause containing "超时" (timeout) is recognized only as transient and the unrecognized part dropped -> Cloudflare silent backoff / handoff
    text = f"blocked: {RELAY_NOTE};数据库损坏,连接超时"
    acts = [SH.decide("bl-db", text, led).action for _ in range(3)]
    assert "handoff" not in acts and acts[-1] == "human"
    assert all(SH.decide("bl-db2", text, led).edge is False for _ in range(1))      # not treated as an egress-network-side blocker


def test_multiline_cloudflare_page_still_backs_off(led):
    # Fails if: clauses are split on newlines -> block-page body lines (without the word Cloudflare) are pushed to the owner as unrecognized faults
    page = ("<html><head><title>Attention Required! | Cloudflare</title></head>\n<body>\n<h1>Access denied</h1>\n"
            "Why have I been blocked?\nThis website is using a security service to protect itself.\n</body></html>")
    text = f"blocked: auth;认证失败,需要人处理:{page};未 done:排期状态是 doing,不是 done"
    assert [SH.decide("bl-ml", text, led).action for _ in range(3)] == ["retry_later", "retry_later", "handoff"]


def test_legacy_relay_note_with_page_text_still_backs_off(led):
    # Fails if: only the new parenthesized wording is recognized, and the older "(不是号的问题,稍后重试):<text>" (not an account problem, retry later) leftover counts as unrecognized
    text = f"blocked: {Q.CF_BLOCK_TAG}:退避重试 2 次仍被拦(不是号的问题,稍后重试):{CF_TEXT}"
    assert SH._other_causes(text, ()) == []


def test_other_transient_fault_with_cloudflare_takes_regular_transient_path(led):
    # Fails if: other transient faults in non-block-page clauses are ignored (taking the silent CF path) / are pushed to the owner on the spot as unrecognized
    d = SH.decide("bl-tr", f"blocked: {RELAY_NOTE};Lark 接口 429 限流", led)
    assert d.action == "retry_later" and d.edge is False and d.fid != SH.fault_id("bl-tr", SH.TRANSIENT, "cloudflare")


# ---------- dirty tree with multiple files ----------

def test_dirty_tree_with_many_files_and_cloudflare_still_backs_off(led, tmp_path):
    # Fails if: old dispatch joined multi-line porcelain with "; " and _CLAUSE splits on semicolons, so file lines from the 2nd on lack the "工作树脏" (dirty worktree) prefix
    #     -> counted as unrecognized causes, pushing the owner even for a pure Cloudflare block (old park records still use this form; selfheal must recognize it)
    files = "; ".join([" M src/a.py", "?? tests/b.py", "A  docs/c.md", "R  old.py -> new.py", ' M "\\344\\270\\255.md"'])
    text = (f"核验没过:blocked: {RELAY_NOTE};工作树脏:工作树不干净:{files};"
            f"未在 origin:有 2 个提交没推到 origin/main(worktree 留着:{tmp_path}/bl-cf)")
    assert _cf_three_beats(led, "bl-dirty5", text) == ["retry_later", "retry_later", "handoff"]


def test_dispatch_dirty_text_round_trips_through_selfheal(tmp_path):
    # Fails if: selfheal doesn't recognize dispatch.tree_problems' multi-file dirty-tree text (cross-check; changing either side's wording fails)
    git = FakeGit(status=[" M a.py\n?? b.py\n D c.py\n?? d.py\n M e.py\n?? f.py"])
    d = D.Dispatcher(root=tmp_path, git=git, notify=False)
    dirty = d.tree_problems(fetch=False, where=tmp_path)[0].text
    assert "e.py" in dirty and "f.py" not in dirty and ";" not in dirty   # only the first 5 listed; not joined by semicolons (clause boundaries)
    assert SH._other_causes(f"blocked: {RELAY_NOTE};工作树脏:{dirty};未 done:排期状态是 doing,不是 done", ()) == []


def test_porcelain_lookalike_clause_not_after_dirty_is_still_reported(led):
    # Fails if: every porcelain-looking clause is swallowed as boilerplate (those not following the dirty tree are the session's own causes), or real faults after the dirty tree are swallowed
    assert SH.decide("bl-lk", f"blocked: {RELAY_NOTE};?? 待授权", led).action == "human"          # not after the dirty tree
    assert SH.decide("bl-lk4", f"blocked: {RELAY_NOTE};工作树脏:工作树不干净: M a.py;"
                     f"未在 origin:有 2 个提交没推到 origin/main;?? 待授权", led).action == "human"  # another clause in between
    assert SH.decide("bl-lk2", f"blocked: {RELAY_NOTE};工作树脏:工作树不干净: M a.py; database corrupted",
                     led).action == "human"
    assert SH.decide("bl-lk3", f"blocked: {RELAY_NOTE};工作树脏:工作树不干净: M a.py; ?? b.py; 需要 Alex 授权",
                     led).action == "human"


def test_dirty_file_names_with_semicolons_or_spaces_do_not_leak_clauses(tmp_path):
    # Fails if: dispatch splices a semicolon from a filename verbatim (porcelain doesn't quote semicolons) -> selfheal splits mid-filename and the rest counts as unrecognized;
    #     spaces: porcelain quotes those itself (real git output); quoted paths must be recognized whole
    git = FakeGit(status=['?? foo;bar.py\n?? "my file.py"\n?? a\uff1bb.py\n M ok.py'])
    dirty = D.Dispatcher(root=tmp_path, git=git, notify=False).tree_problems(fetch=False, where=tmp_path)[0].text
    assert SH._other_causes(f"blocked: {RELAY_NOTE};工作树脏:{dirty}", ()) == []
    legacy = 'blocked: ' + RELAY_NOTE + ';工作树脏:工作树不干净: M a.py; ?? "my file.py"; M "\\344.md"'
    assert SH._other_causes(legacy, ()) == []
    # Lines right after the dirty tree that can't be confirmed as file lines (English sentences with spaces / Chinese) are always reported: over-report rather than miss
    for reason in ("A required permission is missing", "A required permission is missing for config.py",
                   "M database corrupted", "?? 待授权", "M No space left on device"):
        assert SH._other_causes('blocked: ' + RELAY_NOTE + ';工作树不干净: M a.py; ' + reason, ()), reason
