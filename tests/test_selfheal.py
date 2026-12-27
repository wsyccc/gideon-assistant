# -*- coding: utf-8 -*-
"""Self-healing for stuck dispatch items: classification / convergence gate / persistence gate / declaration gate / end-to-end auto-redispatch.
Mutation check: putting REVIEW back into HUMAN, dropping the stalled criterion, dropping reported dedup, or deleting a declaration entry each turns tests red.
Block / verification texts and owner card texts below are Chinese by design (they exercise the Chinese parsers and Lark cards)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon.dev import backlog as B
from gideon.dev import dispatch as D
from gideon.dev import selfheal as SH
from tests import test_dispatch as TD
from tests.test_dispatch import SIDS, FakeGit, item_file

env = TD.env                      # reuse dispatch's fake claude / temp repo fixtures

ROOT = Path(__file__).resolve().parents[1]
SCAN_FILES = ["src/gideon/dev/dispatch.py", "src/gideon/dev/selfheal.py"]

C8520 = ("核验没过,修复 2 轮仍不过:review 有未修 high/medium:dev-review 还有 4 条未修的 high/medium:"
         "[medium] a.py:x; [medium] b.py:y; [medium] c.py:z; [medium] d.py:w")
C451 = "要 Lark 权限(控制台授权 contact:user.base:readonly)+ 重启 feishu-bot 才生效"


@pytest.fixture
def led(tmp_path):
    t = [datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)]
    lg = SH.Ledger(tmp_path / "d", lambda: t[0])
    lg.t = t
    return lg


# ---------- Classification: decided by code, not the model ----------

@pytest.mark.parametrize("text,kinds", [
    (C8520, [SH.REVIEW]),
    ("claude 限流 429,稍后重试", [SH.TRANSIENT]),
    ("pre-push 测试抖动 timeout", [SH.TRANSIENT]),
    ("需要在 DSM 控制台授权并付费订阅", [SH.HUMAN]),
    ("要把端口暴露到公网,需要 Alex 拍板", [SH.HUMAN]),
    ("常驻服务还在跑旧版本:feishu-bot", [SH.DEPLOY]),
    ("生成物漂移,需要 gen", [SH.DEPLOY]),
    ("排期状态是 open,不是 done", [SH.HUMAN]),          # unrecognized → reported right away
])
def test_classify(text, kinds):
    assert [c.kind for c in SH.classify(text)] == kinds


def test_classify_uses_problem_kinds_not_only_text():
    assert SH.REVIEW in [c.kind for c in SH.classify("whatever", ("review_blockers",))]
    assert SH.DEPLOY in [c.kind for c in SH.classify("whatever", ("service_stale",))]


# ---------- Replay: review left 4 mediums → auto-redispatch without bothering anyone ----------

def test_replay_c8520_redispatches_quietly_then_converges(led):
    d1 = SH.decide("bl-c8520f74", C8520, led, head="aaa")
    assert d1.action == "redispatch" and d1.kind == SH.REVIEW
    d2 = SH.decide("bl-c8520f74", C8520.replace("4 条", "2 条"), led, head="bbb")     # new commits, count decreasing
    assert d2.action == "redispatch"
    d3 = SH.decide("bl-c8520f74", C8520.replace("4 条", "1 条"), led, head="ccc")
    assert d3.action == "redispatch"


def test_stall_gate_two_rounds_without_commit_or_drop_stops_and_reports(led):
    # Red: drop the stalled criterion → redispatch forever
    SH.decide("bl-x", C8520, led, head="aaa")                                          # baseline
    assert SH.decide("bl-x", C8520, led, head="aaa").action == "redispatch"           # round 1, zero commits
    d = SH.decide("bl-x", C8520, led, head="aaa")                                      # round 2, zero commits → stop
    assert d.action == "stall" and d.tried and "未修 4" in d.tried[0]
    head, body = SH.human_text("bl-x", "标题", d, C8520)
    assert head.startswith("bl-x「标题」") and "已自动试过" in body and "为什么停止自愈" in body


def test_stall_gate_commits_but_count_not_dropping_also_stops(led):
    SH.decide("bl-y", C8520, led, head="a")
    assert SH.decide("bl-y", C8520, led, head="b").action == "redispatch"             # commits but 4→4, not decreasing
    assert SH.decide("bl-y", C8520, led, head="c").action == "stall"


def test_stall_counter_resets_on_progress(led):
    SH.decide("bl-z", C8520, led, head="a")
    assert SH.decide("bl-z", C8520, led, head="a").action == "redispatch"             # bad 1
    assert SH.decide("bl-z", C8520.replace("4 条", "2 条"), led, head="b").action == "redispatch"   # progress, reset
    assert SH.decide("bl-z", C8520.replace("4 条", "2 条"), led, head="b").action == "redispatch"   # bad 1
    assert SH.decide("bl-z", C8520.replace("4 条", "1 条"), led, head="c").action == "redispatch"


# ---------- Transient faults / persistence gate ----------

def test_transient_backs_off_then_reports_once(led):
    # Red: drop the reported dedup → reported every tick
    t = "限流 429 稍后重试"
    a = SH.decide("bl-t", t, led)
    assert a.action == "retry_later" and a.retry_at > led.clock().isoformat() and "5 分钟" in a.note
    assert SH.decide("bl-t", t, led).action == "retry_later"
    d = SH.decide("bl-t", t, led)
    assert d.action == "human" and d.tried
    led.mark_reported(d.fid)
    assert SH.decide("bl-t", t, led).action == "quiet"                                 # one report per period


def test_fault_identity_ignores_paths_and_uuids():
    a = "会话没起来 rc=-3,看 /x/gideon-state/relay/dddddddd-0000-1111-2222-333333333333/run-000.json"
    b = "会话没起来 rc=-3,看 /y/worktrees/bl-abcdef12/eeeeeeee-0000-1111-2222-333333333333/run-000.json"
    assert SH.fault_id("bl-1", "transient", a) == SH.fault_id("bl-1", "transient", b)


def test_daily_watermark_is_line_count_not_timestamp(led):
    led.daily("healed", item="a")
    rows = led.daily_pending()
    led.daily("healed", item="b")                       # appended after reading, before marking (same second)
    led.daily_mark_sent(rows)
    assert [r["item"] for r in led.daily_pending()] == ["b"]


def test_failed_push_does_not_mark_reported(env, monkeypatch):
    # Red: mark_reported without checking push's return value → human asks silently lost forever
    monkeypatch.setattr(D.R, "push_passive", lambda t, b, category="x": "推送未成功")
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, "block:要 Alex 拍板", ())])
    assert d.ledger().get(SH.fault_id(it.id, SH.HUMAN, outs[0].detail))["reported"] is False
    assert it.id not in d._handled


def test_failed_push_is_flushed_on_next_tick(env, monkeypatch):
    # Red: no resend path → failed human-ask pushes lost forever
    monkeypatch.setattr(D.R, "push_passive", lambda t, b, category="x": "推送未成功")
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, "block:要 Alex 拍板", ())])
    assert len(d.ledger().unsent_all()) == 1
    d.backlog.transition(it.id, "start", "")                       # only still-stuck items are re-sent (backlog status checked first)
    sent = []
    monkeypatch.setattr(D.R, "push_passive", lambda t, b, category="x": sent.append(t) or "")
    assert D.flush_unsent(d.ledger(), d.backlog) == 1 and sent[0].startswith(it.id)
    assert d.ledger().unsent_all() == [] and d.ledger().get(SH.fault_id(it.id, SH.HUMAN, outs[0].detail))["reported"]


def test_deploy_step_exception_escalates_not_crashes_queue(env):
    import subprocess
    def boom(argv):
        raise subprocess.TimeoutExpired(argv, 1)
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "生成物漂移,需要 gen", ())], step_runner=boom)
    assert outs[0].result == D.UNVERIFIED and any("要你看" in t for t, _ in env.pushed)


def test_summary_lock_skips_when_another_tick_holds_it(env):
    led = SH.Ledger(D.state_dir())
    led.daily("healed", item="bl-1", what="x")
    with led.lock("summary") as got:
        assert got and D.send_daily_summary(led) is False and not env.pushed


def test_ledger_rmw_is_serialized_across_threads(led):
    # Red: read-modify-write without a lock → concurrent beats lose updates (beats < 40)
    import threading
    ts = [threading.Thread(target=lambda: [led.beat("f", "bl-1", "transient", "x") for _ in range(10)]) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert led.get("f")["beats"] == 40


def test_unsent_add_waits_for_flush_lock_and_is_not_lost(led):
    import threading, time
    led.unsent_add("a", "f", "h", "b")
    got = []
    def adder():
        led.unsent_add("b", "f2", "h2", "b2"); got.append(1)
    with led.lock("unsent") as ok:
        assert ok
        th = threading.Thread(target=adder); th.start(); time.sleep(0.2)
        assert not got                                   # appends are blocked while the lock is held, so they can't be overwritten
        led.unsent_set([])
    th.join(5)
    assert [r["item"] for r in led.unsent_all()] == ["b"]


def test_deploy_steps_run_in_the_item_worktree(env):
    seen = []
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "生成物漂移,需要 gen", ()), "ok"],
                           step_runner=lambda argv: seen.append(argv) or (0, ""))
    assert seen and all(str(D.worktree_dir(it.id)) in a[0] for a in seen)


def test_nonauto_item_in_retry_is_reselected_after_backoff(env):
    it = env.bl.add("点名的", auto=False)
    D.retry_set(it.id, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    assert env.dispatcher(FakeGit()).next_item().id == it.id
    D.retry_set(it.id, (datetime.now(timezone.utc) + timedelta(minutes=9)).isoformat())
    assert env.dispatcher(FakeGit()).next_item() is None


def test_fault_identity_ignores_numbers():
    assert SH.fault_id("bl-1", "transient", "超时 30s 第 2 次") == SH.fault_id("bl-1", "transient", "超时 45s 第 9 次")


def test_recovery_goes_to_daily_summary_only(led):
    SH.decide("bl-r", "限流 429", led)
    assert led.clear_item("bl-r")                                                      # recovered: ledger cleared + written to daily
    rows = led.daily_pending()
    assert [r["kind"] for r in rows] == ["recovered"]
    title, body = SH.daily_text(rows)
    assert "bl-r" in body and "自愈汇总" in title
    led.daily_mark_sent(rows)
    assert led.daily_pending() == []


# ---------- Replay: needs a Lark permission + a restart ----------

def test_replay_451_restart_auto_permission_reported_only_if_still_needed(led):
    d = SH.decide("bl-451b7443", C451, led)
    assert d.action == "deploy" and "另有要 Alex 做的" in d.note                     # permission not detected → still reported after deploying
    led2 = SH.Ledger(led.dir.parent / "d2", led.clock)
    d = SH.decide("bl-451b7443", C451, led2, human_probe=lambda t: True)              # permission already present
    assert d.action == "deploy" and "另有要 Alex 做的" not in d.note


def test_human_only_notifies_unless_probe_satisfied(led):
    assert SH.decide("bl-h", "需要 Alex 拍板", led).action == "human"
    assert SH.decide("bl-h2", "需要 Alex 拍板", led, human_probe=lambda t: True).action == "redispatch"


# ---------- Declaration gate ----------

def test_every_push_site_declares_a_selfheal_path():
    # Red: deleting any entry from config/selfheal_declarations.toml turns this red
    assert SH.declaration_problems(ROOT, SCAN_FILES) == []


def test_declaration_gate_catches_missing_bad_known_and_stale(tmp_path):
    (tmp_path / "config").mkdir()
    src = tmp_path / "m.py"
    src.write_text("def a():\n    R.push_passive('t', 'b')\ndef b():\n    x = 'push_passive'  # push_passive\n")
    (tmp_path / "config" / "selfheal_declarations.toml").write_text("")
    assert any("m.py:a" in p for p in SH.declaration_problems(tmp_path, ["m.py"]))
    for body, frag in [('kind = "bogus"', "is not in"), ('kind = "known"', "ref"), ('kind = "known"\nref = "bl-12345678"', None)]:
        (tmp_path / "config" / "selfheal_declarations.toml").write_text(f'[[send]]\nfile = "m.py"\nfunc = "a"\n{body}\n')
        probs = SH.declaration_problems(tmp_path, ["m.py"])
        assert (frag is None and probs == []) or (frag and any(frag in p for p in probs))
    (tmp_path / "config" / "selfheal_declarations.toml").write_text(
        '[[send]]\nfile = "m.py"\nfunc = "a"\nkind = "own"\n[[send]]\nfile = "m.py"\nfunc = "gone"\nkind = "own"\n')
    assert any("gone" in p for p in SH.declaration_problems(tmp_path, ["m.py"]))


# ---------- End to end: dispatcher auto-redispatch / backoff / escalation ----------

class HeadGit(FakeGit):
    """Each HEAD query returns a different sha (simulating a new commit per round); same=True keeps it fixed (zero commits)."""

    def __init__(self, same=False, **kw):
        super().__init__(**kw)
        self.same, self.n = same, 0

    def __call__(self, root, *args):
        if args == ("rev-parse", "--verify", "-q", "HEAD^{commit}"):
            self.n += 0 if self.same else 1
            return 0, f"{self.n:040d}"
        return super().__call__(root, *args)


def _verdicts(env, d, seq):
    """Verification results in order (each element = (result, detail, kinds) or 'ok')."""
    it = iter(seq)

    def verify(item_id, where=None, ops=False):
        r = next(it)
        if r == "ok":
            return D.Verdict(D.VERIFIED, "ok")
        res, detail, kinds = r
        return D.Verdict(res, detail, [D.Problem(k, detail) for k in kinds])
    d.verify = verify


def _run_one(env, git, seq, sids=SIDS, **kw):
    it = env.bl.add("修审查", auto=True)
    env.set_plan(session=True, marker="done", item_file=item_file(env, it))
    d = env.dispatcher(git, notify=True, sids=sids, max_repairs=0, **kw)
    _verdicts(env, d, seq)
    return it, d, d.run(it.id)


def test_e2e_review_unsettled_is_redispatched_without_notifying_and_recorded(env):
    it, d, outs = _run_one(env, HeadGit(), [
        (D.UNVERIFIED, C8520, ("review_blockers",)),
        (D.UNVERIFIED, C8520.replace("4 条", "2 条"), ("review_blockers",)),
        "ok"])
    assert [o.result for o in outs] == [D.VERIFIED], outs
    assert len(env.calls()) == 3                                   # first round + 2 automatic redispatches
    assert "keep fixing + re-review" in env.calls()[1]["argv"][-1]           # the redispatch prompt is "keep fixing"
    assert not any("要你看" in t for t, _ in env.pushed)            # healed without bothering anyone
    assert it.id not in D.parked_ids()
    rows = d.ledger().daily_pending()
    assert [r["kind"] for r in rows].count("healed") == 2 and rows[-1]["kind"] == "recovered"
    assert d.ledger().get(SH.fault_id(it.id, SH.REVIEW, "review")) == {}      # ledger cleared after recovery


def test_e2e_no_new_commits_two_rounds_stops_and_pushes_alex_immediately(env):
    # Red: drop the convergence gate → dispatches to the cap and never pushes
    it, d, outs = _run_one(env, HeadGit(same=True), [(D.UNVERIFIED, C8520, ("review_blockers",))] * 6)
    assert outs[0].result == D.UNVERIFIED and len(env.calls()) == 3          # baseline round + 2 zero-commit rounds → stop
    [(t, b)] = [(t, b) for t, b in env.pushed if "要你看" in t]
    assert t.startswith(f"{it.id}「修审查」") and "已自动试过" in b and "为什么停止自愈" in b
    assert it.id in D.parked_ids()


def test_e2e_human_item_pushed_immediately_not_only_at_queue_end(env):
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, "block:要 Alex 在手机上点确认", ())])
    assert outs[0].result == D.BLOCKED and len(env.calls()) == 1
    assert env.pushed[0][0].startswith(f"{it.id}「修审查」卡住了") and "要你做" in env.pushed[0][1]


def test_e2e_transient_defers_to_next_beat_silently(env):
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "会话没起来 rc=-3 限流", ())])
    assert len(env.calls()) == 1 and not env.pushed                     # no push, no immediate redispatch
    assert it.id in D.retry_waiting() and it.id not in D.parked_ids()
    assert d.next_item() is None                                        # queue doesn't pick it up during backoff
    assert D.retry_waiting(datetime.now(timezone.utc) + timedelta(hours=1)) == set()


def test_e2e_deploy_step_executed_and_read_back_then_redispatched(env):
    ran = []
    it, d, outs = _run_one(env, FakeGit(), [
        (D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot", ("service_stale",)), "ok"],
        service_gate=lambda root, sleep=None: (ran.append(1) or ""))
    assert [o.result for o in outs] == [D.VERIFIED] and len(env.calls()) == 2
    assert "Dispatch ran the closing deploy steps itself" in env.calls()[1]["argv"][-1]
    assert not env.pushed or not any("要你看" in t for t, _ in env.pushed)


def test_e2e_deploy_readback_failure_escalates_to_human(env):
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot", ("service_stale",))],
                           service_gate=lambda root, sleep=None: "仍是旧版本")
    assert len(env.calls()) == 1 and any("要你看" in t for t, _ in env.pushed)


def test_e2e_deploy_bot_busy_retries_later_then_succeeds_without_pushing_alex(env):
    # Replay: the bot was replying to Elsa and autosync didn't restart → old code pushed "restart read back old version / needs your decision".
    # Red: drop the restart-idle / DEPLOY_BUSY branch of _run_deploy_steps (or change _heal's retry_later) → owner pushed, no retry scheduled
    gate = {"bad": "feishu-bot:跑的是 8a388f1c"}
    restarted = []

    def restarter(root, sleep=None):
        restarted.append(1)
        if len(restarted) == 1:
            return ["feishu-bot"], []                # first time: still busy after two rounds, not restarted
        gate["bad"] = ""                             # second time: done being busy, restart succeeds
        return [], []
    stale = (D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot service_stale", ("service_stale",))
    it, d, outs = _run_one(env, FakeGit(), [stale], service_gate=lambda root, sleep=None: gate["bad"],
                           idle_restarter=restarter)
    assert not env.pushed                                                   # no owner push
    assert it.id in D.retry_waiting() and it.id not in D.parked_ids()       # delayed retry scheduled
    assert any("机器人在忙" in r.get("what", "") for r in d.ledger().daily_pending())
    D.retry_set(it.id, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())   # retry time reached
    assert d.next_item().id == it.id
    env.set_plan(session=True, marker="done", item_file=item_file(env, it))
    _verdicts(env, d, [stale, "ok"])
    outs2 = d.run(it.id)
    assert [o.result for o in outs2] == [D.VERIFIED] and len(restarted) == 2
    assert not any("要你看" in t for t, _ in env.pushed)


def test_human_card_for_deploy_failure_is_plain_no_codes_or_hashes(led):
    # Red: human_text reverts to the single "卡在:<raw text>" format / no scrub → service_stale and 8a388f1c leak, failing the plain-language gate
    from gideon import plainout as PO
    d = SH.Decision("human", SH.DEPLOY, "自动执行部署步骤没过(读回仍不对)",
                    tried=["重启服务读回仍旧版本:feishu-bot:跑的是 8a388f1c,仓里依赖已是 0123abcd"])
    real = ("service_stale:常驻服务还在跑旧版本:feishu-bot:跑的是 8a388f1c,仓里依赖已是 a5e61ef8(等 autosync 换码,或看 "
            "`bin/gideon-dev deploy reload`;失败已推 service.silent)(worktree 留着:/home/alex/.local/state/gideon/worktrees/bl-b52f43c9)")
    head, body = SH.human_text("bl-b52f43c9", "说人话", d, real)          # real verification text from 11-03 16:27Z
    assert PO.problem(body) is None
    assert not [x for x in ("service_stale", "8a388f1c", "0123abcd", "a5e61ef8", "/home/", "bin/", "`") if x in body]
    assert "还在跑旧代码" in body                                         # known blockers use fixed plain wording (red: PLAIN_KNOWN not applied)
    _, other = SH.human_text("bl-x", "t", SH.Decision("human", SH.HUMAN), "要授权:见 留着:/home/alex/x/y.txt 和 run_it")
    assert PO.problem(other) is None and "/home/" not in other and "run_it" not in other
    assert "已自动试过" in body and "为什么停止自愈" in body and head.startswith("bl-b52f43c9「说人话」")


def test_restart_stale_when_idle_waits_another_round_then_reports_busy(tmp_path, monkeypatch):
    # Red: waits only one round (rounds ignored) / busy treated as restart success → wrong return value
    from gideon.dev import deploy as DP
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.toml").write_text("")
    sv = type("S", (), {"id": "feishu-bot", "host": "server", "kind": "pm2", "deps": (), "script": ""})()
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(DP, "load_services", lambda root: [sv])
    monkeypatch.setattr(DP, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(DP, "version_stale", lambda s, root, jl: "旧")
    monkeypatch.setattr(D, "code_not_current", lambda root, svs: "")
    calls = []
    busy_line = ["⚠ pm2 feishu-bot: still processing messages after waiting 600s, not restarted (force it separately if needed)"]
    monkeypatch.setattr(DP, "restart_when_idle", lambda sid, w, root=None, sleep=None, **k: calls.append(sid) or busy_line)
    assert D.restart_stale_when_idle(tmp_path, sleep=lambda s: None) == (["feishu-bot"], []) and len(calls) == 2
    seq = iter([busy_line, ["pm2 feishu-bot:已重启 online"]])
    calls.clear()
    monkeypatch.setattr(DP, "restart_when_idle", lambda sid, w, root=None, sleep=None, **k: calls.append(sid) or next(seq))
    assert D.restart_stale_when_idle(tmp_path, sleep=lambda s: None) == ([], []) and len(calls) == 2
    # idle but pm2 won't start → recorded as failure (red: ⚠ non-busy lines don't go to failed; an offline process is read back as "already current")
    monkeypatch.setattr(DP, "restart_when_idle", lambda sid, w, root=None, sleep=None, **k: ["pm2 feishu-bot:⚠ 重启后未 online"])
    busy, failed = D.restart_stale_when_idle(tmp_path, sleep=lambda s: None)
    assert busy == [] and failed and failed[0].startswith("feishu-bot:")


def test_e2e_deploy_restart_failure_beats_busy_and_reports(env):
    # one service busy and another failed to restart / or read back "not stale" (offline) → both reported as failures, ⛔ not delayed as busy. Red: failed not prioritized / ignored
    seen = ["feishu-bot:旧"]
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot", ("service_stale",))],
                           service_gate=lambda root, sleep=None: seen.pop(0) if seen else "",   # offline after restart: readback empty
                           idle_restarter=lambda root, sleep=None: (["elsa"], ["feishu-bot:⚠ 重启后未 online"]))
    assert any("要你看" in t for t, _ in env.pushed) and it.id not in D.retry_waiting()


# ---------- Taking over q_runner: order / pause and resume ----------

def test_order_file_drives_next_item_and_pause_resume(env, monkeypatch):
    monkeypatch.setattr(D, "server_gate", lambda host=None: "")
    a = env.bl.add("a", priority="P0", auto=True)
    b = env.bl.add("b", priority="P3", auto=False)
    d = env.dispatcher(FakeGit())
    assert d.next_item().id == a.id
    D.set_order([b.id, a.id])
    assert D.order_ids() == [b.id, a.id]
    assert d.next_item().id == b.id                                     # human-set order first; named items don't need auto
    from gideon.dev import cli as DCLI
    assert DCLI.main(["dispatch", "order"]) == 0
    assert D.order_ids() == [b.id, a.id]                                # read only, not cleared
    assert DCLI.main(["dispatch", "order", "--clear"]) == 0
    D.set_order([])
    assert d.next_item().id == a.id


def test_daily_summary_sent_once_per_day(env, monkeypatch):
    led = SH.Ledger(D.state_dir())
    led.daily("healed", item="bl-1", what="x")
    assert D.send_daily_summary(led) is True and len(env.pushed) == 1
    led.daily("healed", item="bl-2", what="y")
    assert D.send_daily_summary(led) is False                           # not resent the same day


def test_deploy_busy_does_not_use_up_failure_budget_until_busy_max(env):
    # Red: busy counts as a deploy failure (drop busy_beat) → reported at the 4th time via PERSIST_BEATS; or no DEPLOY_BUSY_MAX → never reported
    stale = (D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot", ("service_stale",))
    it, d, outs = _run_one(env, FakeGit(), [stale], service_gate=lambda root, sleep=None: "feishu-bot:旧",
                           idle_restarter=lambda root, sleep=None: (["feishu-bot"], []))
    for _ in range(D.DEPLOY_BUSY_MAX - 2):
        d._heal(env.bl.get(it.id), outs[0], None)
    assert not env.pushed and it.id in D.retry_waiting()                 # 5th time still only a delayed retry
    d._heal(env.bl.get(it.id), outs[0], None)
    assert any("要你看" in t for t, _ in env.pushed)                       # reported only when busy the 6th time


def test_deploy_busy_with_pending_human_step_still_reports_it(env):
    # Red: the busy branch goes straight to retry_later and swallows the "另有要 Alex 做的" (authorization)
    txt = "要 Lark 权限(控制台授权 contact:user.base:readonly)+ 常驻服务还在跑旧版本:feishu-bot"
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, txt, ("service_stale",))],
                           service_gate=lambda root, sleep=None: "feishu-bot:旧",
                           idle_restarter=lambda root, sleep=None: (["feishu-bot"], []))
    [(t, b)] = [(t, b) for t, b in env.pushed if "要你看" in t]
    assert "Lark 权限" in b and "还在跑旧代码" in b                              # plain clauses: both the human ask and the restart are present


def test_restart_stale_when_idle_refuses_when_main_tree_dirty_or_behind(tmp_path, monkeypatch):
    # Red: a dirty / behind-main main tree still calls restart_when_idle → restart on old code with a false stamp, readback misjudged as deployed
    from gideon.dev import deploy as DP
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.toml").write_text("")
    sv = type("S", (), {"id": "feishu-bot", "host": "server", "kind": "pm2", "deps": (), "script": ""})()
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(DP, "load_services", lambda root: [sv])
    monkeypatch.setattr(DP, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(DP, "version_stale", lambda s, root, jl: "旧")
    calls = []
    monkeypatch.setattr(DP, "restart_when_idle", lambda *a, **k: calls.append(1) or ["ok"])
    monkeypatch.setattr(D, "code_not_current", lambda root, svs: "运行机主工作树有没收进仓的改动(x.py)")
    busy, failed = D.restart_stale_when_idle(tmp_path, sleep=lambda s: None)
    assert calls == [] and busy == [] and D.CODE_NOT_CURRENT in failed[0]
    # up to date at the start, dirty while waiting for idle: the guard must be passed to restart_when_idle for an in-lock recheck; the ⚠ line is recorded as a failure under "拉不到新代码"
    # (red: guard not passed / guard without CODE_NOT_CURRENT)
    state = {"why": ""}
    monkeypatch.setattr(D, "code_not_current", lambda root, svs: state["why"])

    def fake_restart(sid, w, root=None, sleep=None, guard=None, **k):
        state["why"] = "主树脏"
        return [f"⚠ pm2 {sid}:{guard()}"] if guard and guard() else ["ok"]
    monkeypatch.setattr(DP, "restart_when_idle", fake_restart)
    busy, failed = D.restart_stale_when_idle(tmp_path, sleep=lambda s: None)
    assert busy == [] and failed and D.CODE_NOT_CURRENT in failed[0]
    # very long dirty paths: the marker at the end must survive the 120-char truncation (red: truncating before checking the marker → misreported as restart failure)
    monkeypatch.setattr(DP, "restart_when_idle", lambda sid, *a, **k: [f"⚠ pm2 {sid}:改动({'x' * 200}),{D.CODE_NOT_CURRENT}"])
    state["why"] = ""
    monkeypatch.setattr(D, "code_not_current", lambda root, svs: "")
    busy, failed = D.restart_stale_when_idle(tmp_path, sleep=lambda s: None)
    assert failed and D.CODE_NOT_CURRENT in failed[0]


def test_code_not_current_sees_dirty_tree_and_behind_main(monkeypatch, tmp_path):
    # Red: dirty files outside deps block / dirty, untracked, renamed-in or special-character files inside deps don't block / only dirty checked, not behind /
    # status or fetch failure treated as clean
    sv = type("S", (), {"id": "feishu-bot", "deps": ("services/feishu_bot", "src/gideon"), "script": ""})()
    monkeypatch.setattr(D, "deps_behind_main", lambda root, s, git=None, **k: False)

    def st(entries, rc=0, fetch_rc=0):   # fake git: status in -z format; ?? entries are listed only with explicit --untracked-files=all
        def g(root, *a):
            if a[0] == "status":
                keep = [e for e in entries if "--untracked-files=all" in a or not e.startswith("??")]
                return rc, "\0".join(keep) + ("\0" if keep else "")
            return (fetch_rc, "") if a[0] == "fetch" else (0, "")
        return g
    assert "没收进仓" in D.code_not_current(tmp_path, [sv], git=st([" M services/feishu_bot/x.py"]))
    assert "没收进仓" in D.code_not_current(tmp_path, [sv], git=st(["?? services/feishu_bot/new.py"]))
    assert "没收进仓" in D.code_not_current(tmp_path, [sv], git=st(["R  tmp/a.py", "services/feishu_bot/a.py"]))
    assert "没收进仓" in D.code_not_current(tmp_path, [sv], git=st([" M services/feishu_bot/中文 a.py"]))
    assert D.code_not_current(tmp_path, [sv], git=st([" M services/android_checkin/c.json", "?? src/gideonx.py"])) == ""
    assert "读不出" in D.code_not_current(tmp_path, [sv], git=st([], rc=128))
    assert "fetch 失败" in D.code_not_current(tmp_path, [sv], git=st([], fetch_rc=1))
    monkeypatch.setattr(D, "deps_behind_main", lambda root, s, git=None, **k: k.get("strict") is True)   # the check before restart must be strict
    out = D.code_not_current(tmp_path, [sv], git=st([]))
    assert "落后 main" in out and "feishu-bot" in out


def test_e2e_deploy_with_main_tree_not_current_reports_root_cause_plainly(env):
    # Red: main tree not up to date treated as "restart failed" / delayed as busy; the card leaks paths
    from gideon import plainout as PO
    it, d, outs = _run_one(env, FakeGit(), [(D.UNVERIFIED, "常驻服务还在跑旧版本:feishu-bot", ("service_stale",))],
                           service_gate=lambda root, sleep=None: "feishu-bot:旧",
                           idle_restarter=lambda root, sleep=None: (
                               [], [f"运行机主工作树有没收进仓的改动(services/feishu_bot/x.py),{D.CODE_NOT_CURRENT}"]))
    cards = [b for t, b in env.pushed if "要你看" in t]
    assert cards and it.id not in D.retry_waiting()
    assert "拉不到新代码" in cards[-1] and "重启服务失败" not in cards[-1] and "services/" not in cards[-1]
    assert PO.problem(cards[-1]) is None
    ok, what = d._run_deploy_steps("service_stale")                 # the message states the root cause, ⛔ not "重启服务失败"
    assert not ok and D.CODE_NOT_CURRENT in what and not what.startswith("重启服务失败")


def test_plain_keeps_human_asks_in_parens_and_in_known_deploy_clause():
    # Red: deleting whole parentheses / replacing whole known-blocker sentences → owner asks like authorization or login disappear from the card
    a = SH._plain("常驻服务还在跑旧版本:feishu-bot(要 Alex 在手机上点授权)", 200)
    assert "还在跑旧代码" in a and "授权" in a
    b = SH._plain("重启服务读回仍旧版本,需要 Alex 登录 Google 控制台", 200)
    assert "还在跑旧代码" in b and "登录" in b
    c = SH._plain("service_stale:跑的是 8a388f1c(等 autosync 换码,要 Alex 在手机上点授权)", 200)
    assert "授权" in c                       # parentheses mixing technical notes: only the human-ask part is kept
    assert "autosync" not in c and "8a388f1c" not in c


def test_git_timed_never_raises_or_hangs(monkeypatch, tmp_path):
    # Red (review, medium): git hangs / fails to start while holding restart_lock → raises or holds the lock forever
    import subprocess as sp
    seen = {}

    def boom(argv, **kw):
        seen.update(kw)
        raise sp.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(D.subprocess, "run", boom)
    assert D._git_timed(tmp_path, "status") == (1, "") and seen.get("timeout") == 30
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(FileNotFoundError("git")))
    assert D._git_timed(tmp_path, "status") == (1, "")


def test_restart_stale_guard_is_per_service_and_pending_is_a_target(tmp_path, monkeypatch):
    # Red (review, medium): (1) guard looks at all local services → one unrelated service's dirty deps blocks other restarts;
    # (2) only version_stale non-empty is picked → pending-swap markers left by reload_stale when busy (version_stale returns "" when deps are deleted) are never picked up
    from gideon.dev import deploy as DP
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.toml").write_text("")
    mk = lambda sid: type("S", (), {"id": sid, "host": "server", "kind": "pm2", "deps": (sid,), "script": ""})()
    bot, other, pend = mk("feishu-bot"), mk("bark"), mk("exporter")
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(DP, "load_services", lambda root: [bot, other, pend])
    monkeypatch.setattr(DP, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(DP, "version_stale", lambda s, root, jl: "旧" if s.id == "feishu-bot" else "")
    monkeypatch.setattr(DP, "_pending", lambda sid: tmp_path / ("p-yes" if sid == "exporter" else "p-no"))
    (tmp_path / "p-yes").touch()
    monkeypatch.setattr(D, "code_not_current", lambda root, svs: "bark 脏" if any(s.id == "bark" for s in svs) else "")
    calls = []
    monkeypatch.setattr(DP, "restart_when_idle", lambda sid, *a, **k: calls.append(sid) or ["ok"])
    busy, failed = D.restart_stale_when_idle(tmp_path, sleep=lambda s: None)
    assert calls == ["feishu-bot", "exporter"] and failed == [] and busy == []
