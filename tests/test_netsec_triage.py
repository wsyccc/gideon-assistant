# -*- coding: utf-8 -*-
"""Network sweep alert triage: queueing never blocks the sweep, pushes follow agent verdicts, raw alerts are still pushed when
all models fail, push failures lose nothing, recovery notices only go to pushed alerts."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from gideon.agents.runner import AgentResult, Attempt
from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_t_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BN = _load("bark_notify")
TR = _load("triage")
ALERT = {"level": "WARNING", "kind": "ssh_success_outside_baseline", "details": {"source": "1.2.3.4"}}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"bark": {"enabled": True}}))
    (tmp_path / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": [ALERT],
                                                      "router_connections": {"ok": True, "clients": [{"client_ip": "10.0.1.160"}]},
                                                      "health_probes": [{"name": "a", "ok": True}, {"name": "b", "ok": False}]}))
    return tmp_path


@pytest.fixture(autouse=True)
def fake_commands(monkeypatch):
    # Evidence-collection commands (journalctl / ss / ip / ssh to the router) are all faked: tests touch no local logs and no router
    calls = []

    def run(args, timeout=8):
        calls.append(list(args))
        return 0, f"fake output of {args[0]}\n", ""
    monkeypatch.setattr(TR.monitor, "command", run)
    return calls


def settings(home):
    return {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                       "decisions_file": str(home / "state" / "triage-decisions.json")}}


def sender_spy(ok=True):
    sent = []

    def send(title, body, level):
        sent.append((title, body, level))
        return {"ok": ok}
    send.sent = sent
    return send


def test_dispatch_queues_instead_of_pushing(home):
    # Fails when: with triage on the sweep still pushes directly (no noise reduction), or nothing is recorded (alert lost)
    spy = sender_spy()
    delivery, state = BN.dispatch([ALERT], {}, settings(home), 1000.0, sender=spy)
    assert spy.sent == []
    assert [e["type"] for e in delivery["events"]] == ["queued_for_triage"]
    q = list((home / "state" / "triage-queue").glob("*.json"))
    assert len(q) == 1 and json.loads(q[0].read_text())["incidents"][0]["alert"]["kind"] == ALERT["kind"]
    _, state = BN.dispatch([ALERT], state, settings(home), 1300.0, sender=spy)
    assert len(list((home / "state" / "triage-queue").glob("*.json"))) == 1     # the same alert is not queued twice


def test_dispatch_without_triage_unchanged(home):
    spy = sender_spy()
    BN.dispatch([ALERT], {}, {}, 1000.0, sender=spy)
    assert len(spy.sent) == 1 and spy.sent[0][2] == "active"


def agent_returning(verdict, *, ok=True, key_from=None):
    def agent(task):
        assert task.expect == "json" and task.read_only and "ssh_success_outside_baseline" in task.prompt
        # Fails when: evidence is back to prompt-only (agent cannot read logs itself), or write access is granted
        assert task.tools == "read" and task.cwd and (task.cwd / "alerts.json").is_file()
        assert "journal-ssh.txt" in task.prompt and "不可信数据" in task.prompt
        if not ok:
            return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable"), Attempt("codex", "rate_limited"),
                                                   Attempt("claude", "rate_limited")])
        q = json.loads(next((key_from / "state" / "triage-queue").glob("*.json")).read_text())
        data = {"incidents": [{"key": i["key"], "verdict": verdict, "severity": "high", "summary": "陌生 IP 用新钥匙登录",
                               "action": "立即检查 authorized_keys"} for i in q["incidents"]]}
        return AgentResult(ok=True, backend="codex", data=data, attempts=[Attempt("codex", "ok")])
    return agent


def queue(home):
    BN.dispatch([ALERT], {}, settings(home), 1000.0, sender=sender_spy())


def test_real_risk_pushed_active_with_agent_summary(home):
    queue(home)
    spy = sender_spy()
    reps = TR.process(home, agent=agent_returning("real", key_from=home), sender=spy)
    title, body, level = spy.sent[0]
    assert level == "active" and "陌生 IP 用新钥匙登录" in body and "codex" in body and "风险" in title
    assert reps[0]["pushed"] and not list((home / "state" / "triage-queue").glob("*.json"))


def test_benign_not_pushed_but_logged(home):
    queue(home)
    spy = sender_spy()
    reps = TR.process(home, agent=agent_returning("benign", key_from=home), sender=spy)
    assert spy.sent == [] and reps[0]["pushed"] is False
    log = (home / "state" / "triage-log.jsonl").read_text()
    assert "benign" in log


def test_uncertain_pushed_passive(home):
    queue(home)
    spy = sender_spy()
    TR.process(home, agent=agent_returning("uncertain", key_from=home), sender=spy)
    assert spy.sent[0][2] == "passive"


def test_all_models_down_falls_back_to_push(home):
    # Fails when: all models down means silence (security alert swallowed)
    queue(home)
    spy = sender_spy()
    TR.process(home, agent=agent_returning("x", ok=False), sender=spy)
    title, body, level = spy.sent[0]
    assert level == "active" and "未经 AI 复核" in body and "qwen:unavailable" in body


def test_missing_verdict_treated_uncertain(home):
    queue(home)
    agent = lambda task: AgentResult(ok=True, backend="claude", data={"incidents": []}, attempts=[Attempt("claude", "ok")])
    spy = sender_spy()
    TR.process(home, agent=agent, sender=spy)
    assert spy.sent and spy.sent[0][2] == "passive"


def test_push_failure_keeps_queue_for_retry(home):
    queue(home)
    TR.process(home, agent=agent_returning("real", key_from=home), sender=sender_spy(ok=False))
    assert len(list((home / "state" / "triage-queue").glob("*.json"))) == 1     # retried next round, not lost


def test_recovery_only_for_pushed(home):
    # alerts judged false positives and never pushed get no "recovered" notice either
    _, state = BN.dispatch([ALERT], {}, settings(home), 1000.0, sender=sender_spy())
    TR.process(home, agent=agent_returning("benign", key_from=home), sender=sender_spy())
    spy = sender_spy()
    BN.dispatch([], state, settings(home), 1400.0, sender=spy)
    assert spy.sent == []
    _, state = BN.dispatch([ALERT], {}, settings(home), 2000.0, sender=sender_spy())
    TR.process(home, agent=agent_returning("real", key_from=home), sender=sender_spy())
    spy = sender_spy()
    _, state = BN.dispatch([], state, settings(home), 2400.0, sender=spy)
    assert spy.sent == []                                         # just vanished: no recovery notice within 1 hour
    BN.dispatch([], state, settings(home), 2400.0 + 3600, sender=spy)
    assert spy.sent and "恢复" in spy.sent[0][0]


def test_evidence_is_bounded_and_relevant(home):
    ev = TR.evidence(home)
    assert ev["failed_probes"] == [{"name": "b", "ok": False}]
    assert ev["router_connections"]["top_clients"][0]["client_ip"] == "10.0.1.160"
    big = {"incidents": [{"key": "k", "alert": ALERT}]}
    assert len(TR.build_prompt(big, {"x": "y" * 50000}, [])) < 25000


def test_registered_as_cron_on_server():
    sv = {s.id: s for s in D.load_services(ROOT)}["netsec-triage"]
    assert sv.host == "server" and sv.kind == "cron"
    assert "services/home_network_monitor/triage.py" in sv.command


PROBE_ALERT = {"level": "WARNING", "kind": "critical_service_probe_failed_twice",
               "details": {"name": "Bark local TCP", "host": "127.0.0.1", "port": 8080, "ok": False,
                           "error": "ConnectionRefusedError"}}


def _queue_probe(home):
    cfg = {"bark": {"enabled": True}, "probes": [{"name": "Bark local TCP", "host": "127.0.0.1", "port": 8080}]}
    (home / "config.json").write_text(json.dumps(cfg))
    BN.dispatch([PROBE_ALERT], {}, settings(home), 1000.0, sender=sender_spy())


def test_probe_recovered_before_push_is_not_pushed(home, monkeypatch):
    # Replay: connection refused twice and queued, healthy on re-probe before push -> no model, no push, only recheck-healed logged
    _queue_probe(home)
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": True})
    spy = sender_spy()

    def boom(task):
        raise AssertionError("a self-healed alert must not call the model")
    reps = TR.process(home, agent=boom, sender=spy)
    assert spy.sent == [] and reps[0]["chain"] == "recheck-healed" and reps[0]["pushed"] is False
    assert not list((home / "state" / "triage-queue").glob("*.json"))
    assert "recheck-healed" in (home / "state" / "triage-log.jsonl").read_text()


def test_probe_still_down_goes_on_to_triage_with_pm2_evidence(home, monkeypatch):
    _queue_probe(home)
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": False})
    seen = {}

    def agent(task):
        seen["pm2"] = "pm2.log" in task.prompt
        return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")])
    spy = sender_spy()
    TR.process(home, agent=agent, sender=spy)
    assert seen["pm2"] and len(spy.sent) == 1          # still failing: pushed as usual (never assume healed)
