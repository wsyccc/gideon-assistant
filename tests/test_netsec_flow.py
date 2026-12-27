# -*- coding: utf-8 -*-
"""Inspection graph netsec-triage: every conditional edge, push claim and readback by request_id, and a few faults fixed along the way. Model-output and push texts are Chinese by design."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents.runner import AgentResult, Attempt
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"
README = SVC / "README.md"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_g_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BN = _load("bark_notify")
TR = _load("triage")

SSH = {"level": "WARNING", "kind": "ssh_success_outside_baseline", "details": {"source": "1.2.3.4"}}
PROBE = {"level": "WARNING", "kind": "critical_service_probe_failed_twice", "details": {"name": "svc", "port": 1}}
OPS = {"level": "REVIEW", "kind": "collection_incomplete", "details": {}}
DEV = {"level": "REVIEW", "kind": "router_incomplete_tcp_scan_pattern",
       "details": {"client_ip": "10.0.1.50", "syn_sent_targets": [{"ip": "8.8.8.8", "port": 22}]}}
NAMES = ("<NAS>AA:BB:CC:00:00:01>0>0>>\n==L\n1 aa:bb:cc:00:00:01 10.0.1.50 * *\n==A\n"
         "IP address HW type Flags HW address Mask Device\n")


def fake_run(args, timeout=8):
    return (0, NAMES, "") if any("custom_clientlist" in str(a) for a in args) else (1, "", "fake")


@pytest.fixture(autouse=True)
def no_commands(monkeypatch):
    monkeypatch.setattr(TR.monitor, "command", fake_run)


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "ssh.json").write_text(json.dumps({"argv": ["ssh", "fake"]}))
    (tmp_path / "config.json").write_text(json.dumps({
        "bark": {"enabled": True}, "device_names": {"enabled": True, "ssh_json": str(tmp_path / "ssh.json")},
        "probes": [{"name": "svc", "port": 1}],
        "triage": {"known_device_patterns": [{"mac": "AA:BB:CC:00:00:01", "kinds": [DEV["kind"]], "label": "测速"}]}}))
    return tmp_path


def settings(home, **extra):
    return {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                       "decisions_file": str(home / "state" / "triage-decisions.json")}, **extra}


def spy(ok=True):
    sent = []

    def send(title, body, level):
        sent.append((title, body, level))
        return {"ok": ok}
    send.sent = sent
    return send


def agent_of(verdict="real", *, ok=True):
    calls = []

    def agent(task):
        calls.append(task.name)
        if not ok:
            return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")])
        keys = [a["key"] for a in json.loads((task.cwd / "alerts.json").read_text())]
        return AgentResult(ok=True, backend="codex", attempts=[Attempt("codex", "ok")], data={"incidents": [
            {"key": k, "verdict": verdict, "severity": "high", "summary": "s", "action": "无需处理"} for k in keys]})
    agent.calls = calls
    return agent


def queue(home, alerts=(SSH,), now=1000.0):
    BN.dispatch(list(alerts), {}, settings(home, review_consecutive_checks=1), now, sender=spy())
    return next(iter(sorted((home / "state" / "triage-queue").glob("*.json"))))


def queued(home):
    return sorted((home / "state" / "triage-queue").glob("*.json"))


def walk(home, qf, *, agent=None, sender=None, readback=None, now=2000.0):
    """Really run one batch; returns (nodes visited, job)."""
    rnd = TR._Round(home, agent=agent or agent_of(), sender=sender or spy(), now=now, run=fake_run, reviewer=None,
                    search=lambda q: {"results": []}, readback=readback or (lambda rid: None))
    job = TR._Batch(rnd, qf)
    app = job.app()
    _, path = FG.trace(app, {"queue": qf.name})
    return path, job


# ---------------------------------------------------------------- netsec-triage edges

def test_triage_every_conditional_edge_walked(home, monkeypatch):
    # Red if: any conditional edge is removed / changed wrongly (one not visited, or wrong node)
    paths = []

    def go(alerts=(SSH,), **kw):
        for f in queued(home):
            f.unlink()
        path, _ = walk(home, queue(home, alerts), **kw)
        paths.append(path)
        return list(path)

    assert go(agent=agent_of("real"))[-3:] == ["push", "mark_sent", "record"]
    assert "review" in go(agent=agent_of("uncertain"))
    assert go(agent=agent_of("benign"))[-2:] == ["plan", "record"]
    assert go(sender=spy(ok=False))[-2:] == ["push", "release"]
    assert go([DEV])[-2:] == ["identify", "all_known"]
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": True})
    assert go([PROBE]) == ["load", "recheck", "healed"]
    # three resume cases: first create a queue file "claimed, then nothing"
    for status, tail in (("succeeded", ["load", "resume", "mark_sent", "record"]),
                         ("failed", ["load", "resume", "recheck"])):
        for f in queued(home):
            f.unlink()
        qf = _claimed(home)
        old = json.loads(qf.read_text())["push"]["rid"]                  # receipt only under the old id (a redo takes the next one)
        path, _ = walk(home, qf, readback=lambda rid, s=status, o=old: s if rid == o else None)
        paths.append(path)
        assert list(path)[:len(tail)] == tail
    for f in queued(home):
        f.unlink()
    qf = _claimed(home)
    raw = json.loads(qf.read_text())
    raw["push"]["state"] = "sent"
    qf.write_text(json.dumps(raw))
    path, _ = walk(home, qf)
    paths.append(path)
    assert list(path) == ["load", "resume", "record"]
    assert FG.missing_edges(TR._Batch(None, Path("x")).app(), paths) == []


class Crash(BaseException):
    """Simulates the process vanishing mid-send (the push node only catches Exception)."""


def _claimed(home):
    """Reach the send step and "lose the process": the queue file carries the claim."""
    qf = queue(home)

    def die(title, body, level):
        raise Crash()
    with pytest.raises(Crash):
        walk(home, qf, sender=die)
    return qf


# ---------------------------------------------------------------- push: claim → pushing → result + readback

def test_claim_is_on_disk_before_send(home):
    # Red if: send before recording (dying in between leaves it unknown whether it was sent)
    qf = queue(home)
    seen = {}

    def send(title, body, level):
        seen["claim"] = json.loads(qf.read_text())["push"]
        return {"ok": True}
    walk(home, qf, sender=send)
    assert seen["claim"]["state"] == "pushing" and seen["claim"]["rid"].startswith("netsec-triage-")
    assert seen["claim"]["plan"][2] == "active" and not queued(home)


@pytest.mark.parametrize("status", ["succeeded", "unknown", "running"])
def test_resume_after_crash_does_not_resend_or_rerun_model(home, status):
    # Red if: resends what was sent (or is unclear) / calls the model again on resume
    qf = _claimed(home)
    rid = json.loads(qf.read_text())["push"]["rid"]
    asked, s, a = [], spy(), agent_of()
    TR.process(home, agent=a, sender=s, run=fake_run, now=3000.0, readback=lambda r: asked.append(r) or status)
    assert asked == [rid] and s.sent == [] and a.calls == [] and not queued(home)
    (dec,) = json.loads((home / "state" / "triage-decisions.json").read_text()).values()
    assert dec["pushed"] is True and dec["level"] == "active"          # monitor relies on it to send "recovered"


def test_same_rid_when_claim_was_never_written(home, monkeypatch):
    # Red if: the claim can't be written and it crashes after sending → resume resends under a new request_id
    qf, rids = queue(home, [PROBE]), []
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": False})
    monkeypatch.setattr(TR, "_atomic", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(TR.bark_notify, "gideon_sender",
                        lambda cfg, request_id=None: lambda *p: rids.append(request_id) or die())

    def die():
        raise Crash()
    for _ in range(2):
        with pytest.raises(Crash):
            TR.process(home, agent=agent_of(), run=fake_run, now=2000.0, readback=lambda r: None)
    assert rids[0] == rids[1] and rids[0].startswith(f"netsec-triage-{qf.stem}-") and rids[0].endswith("-0")
    with pytest.raises(Crash):                  # judged differently this time: another notification, ⛔ hitting the old receipt counts as sent
        TR.process(home, agent=agent_of("uncertain"), run=fake_run, now=2000.0, readback=lambda r: None)
    assert rids[2] != rids[0]


def test_stuck_batch_does_not_overwrite_newer_decision(home):
    # Red if: back-filling a stuck old batch overwrites the verdict of a later batch with the same key
    qf = queue(home)
    key = json.loads(qf.read_text())["incidents"][0]["key"]
    newer = {"verdict": "real", "pushed": True, "level": "active", "at": 9000.0, "since": 8000.0}
    (home / "state" / "triage-decisions.json").write_text(json.dumps({key: newer}))
    TR.process(home, agent=agent_of("uncertain"), sender=spy(), run=fake_run, now=2000.0)
    assert json.loads((home / "state" / "triage-decisions.json").read_text())[key] == newer and not queued(home)


@pytest.mark.parametrize("status", [None, "failed"])
def test_resume_of_unsent_push_redoes_the_batch(home, status):
    # Red if: a batch certainly not sent is dropped / replaying the original request_id's failed never sends
    qf = _claimed(home)
    old = json.loads(qf.read_text())["push"]["rid"]
    seen = {}

    def send(title, body, level):
        seen["rid"] = json.loads(qf.read_text())["push"]["rid"]
        return {"ok": True}
    a = agent_of()
    TR.process(home, agent=a, sender=send, run=fake_run, now=3000.0,
               readback=lambda r: status if r == old else None)
    assert a.calls == ["netsec-triage"] and not queued(home)
    assert (seen["rid"] != old) == (status == "failed")     # a failed receipt is ⛔ replayed; with no receipt the same id is kept


def test_unsent_probe_claim_is_rechecked_not_resent(home, monkeypatch):
    # Red if: the service self-healed between rounds yet resume sends the fault card composed last round
    qf = queue(home, [PROBE])

    def die(title, body, level):
        raise Crash()
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": False})
    with pytest.raises(Crash):
        walk(home, qf, sender=die)
    monkeypatch.setattr(TR.monitor, "probe", lambda item: {"ok": True})
    s = spy()
    (rep,) = TR.process(home, agent=agent_of(), sender=s, run=fake_run, now=3000.0, readback=lambda r: None)
    assert s.sent == [] and rep["chain"] == "recheck-healed" and not queued(home)


def test_failed_push_drops_claim_and_keeps_queue(home):
    # Red if: after a send failure the claim stays / the queue is gone (alert lost)
    qf = queue(home)
    before = json.loads(qf.read_text())
    assert TR.process(home, agent=agent_of(), sender=spy(ok=False), run=fake_run, now=2000.0,
                      readback=lambda r: None) == []
    assert json.loads(qf.read_text()) == before
    assert not (home / "state" / "triage-decisions.json").exists()


def test_failure_reported_but_receipt_says_sent_is_not_retried(home):
    # Red if: the client reports failure, the receipt says sent / unclear, and the next round resends
    queue(home)
    reps = TR.process(home, agent=agent_of(), sender=spy(ok=False), run=fake_run, now=2000.0,
                      readback=lambda r: "unknown")
    assert reps[0]["pushed"] and not queued(home)


def test_record_failure_after_push_only_redoes_the_record(home, monkeypatch):
    # Red if: recording the verdict fails after push → queue gone and pushed flag lost for good, or re-pushed next round
    real = TR._atomic

    def flaky(path, value):
        if path.name == "triage-decisions.json":
            raise OSError("disk full")
        return real(path, value)
    queue(home)
    s, a = spy(), agent_of()
    monkeypatch.setattr(TR, "_atomic", flaky)
    second = home / "state" / "triage-queue" / "9999-zz.json"      # another batch queued behind
    second.write_text(queued(home)[0].read_text())
    with pytest.raises(OSError):
        TR.process(home, agent=a, sender=s, run=fake_run, now=2000.0)
    assert len(s.sent) == 2                                          # failing to record the first ⛔ blocks the second
    assert [json.loads(f.read_text())["push"]["state"] for f in queued(home)] == ["sent", "sent"]
    monkeypatch.setattr(TR, "_atomic", real)
    TR.process(home, agent=a, sender=s, run=fake_run, now=2300.0)
    assert len(s.sent) == 2 and len(a.calls) == 2 and not queued(home)
    (dec,) = json.loads((home / "state" / "triage-decisions.json").read_text()).values()
    assert dec["pushed"] is True


def test_push_status_reads_executor_receipt(tmp_path, monkeypatch):
    # Red if: readback doesn't recognise the receipt, or takes a running "stopped before sending" as sent
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "s"))
    assert BN.push_status("netsec-triage-x") is None
    st = Store()
    st.begin(request_id="netsec-triage-x", capability="notify.owner_push", kind="write", params={}, params_hash="h",
             actor="alex", principal="cli:alex")
    assert BN.push_status("netsec-triage-x") == "failed"            # just registered, capability lock not taken: nothing sent
    for phase, want in (("prepare", "failed"), ("effect", "running")):
        st.db.execute("update receipts set phase=?", (phase,))
        assert BN.push_status("netsec-triage-x") == want
    st.db.execute("update receipts set phase=null, status='unknown'")   # closed as unknown by recover, old-row style
    assert BN.push_status("netsec-triage-x") == "failed"
    st.db.execute("update receipts set phase='effect', status='running'")
    st.finish("netsec-triage-x", "succeeded")
    assert BN.push_status("netsec-triage-x") == "succeeded"


def test_gideon_sender_passes_request_id(monkeypatch):
    # Red if: request_id isn't passed into the executor, readback never finds it, duplicate push after a crash
    from gideon import notifyclient
    got = []
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: got.append((a, k)) or "succeeded")
    assert BN.gideon_sender({}, request_id="netsec-triage-1")("t", "b", "active")["ok"]
    assert got == [(("t", "b", "netsec.risk", "netsec-triage-1"), {"force": True})]


# ---------------------------------------------------------------- doc and import cost

def test_flow_chart_matches_readme(home):
    # Red if: the graph changes and the doc doesn't
    assert FG.doc_problem(TR._Batch(None, Path("x")).app(), README, TR.FLOW_NAME) is None


def test_idle_rounds_do_not_import_langgraph(tmp_path):
    # Red if: the module top imports flowgraph / langgraph again — monitor (every 5 min) and each empty triage round pay seconds for nothing
    code = ("import sys, json, pathlib; sys.path[:0] = [%r, %r]\n"
            "import bark_notify, triage\n"
            "home = pathlib.Path(%r); (home / 'config.json').write_text('{}')\n"
            "bark_notify.dispatch([], {}, {}, 1.0, sender=lambda *a: {'ok': True}); triage.process(home)\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] == 'langgraph'))\n"
            % (str(SVC), str(ROOT / "src"), str(tmp_path)))
    got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert got.returncode == 0 and got.stdout.strip() == "[]", got.stdout + got.stderr


# ---------------------------------------------------------------- merge signature

def _scan(ports=(22,), reasons=None):
    d = {"client_ip": "10.0.1.50", "syn_sent_targets": [{"ip": "8.8.8.8", "port": p} for p in ports]}
    if reasons:
        d["reasons"] = list(reasons)
    return {"kind": DEV["kind"], "details": d}


def _sig(alert, owners=()):
    return TR.merge_signature(alert, "uncertain", "10.0.1.0/24", {},
                              {"at_alert_syn_sent": [{"owner": o} for o in owners]})


def test_new_port_reason_or_owner_is_not_merged():
    # Red if: within 6 h the same device's changed scan ports / reason / target owner is suppressed as an old alert
    seen = {_sig(_scan((22, 23), ["a"]), ["Microsoft"]): 100.0}
    assert TR.already_pushed(_sig(_scan((22,), ["a"]), ["Microsoft"]), seen, 200.0)          # nothing new → merged
    for new in (_sig(_scan((3389,), ["a"]), ["Microsoft"]), _sig(_scan((22,), ["b"]), ["Microsoft"]),
                _sig(_scan((22,), ["a"]), ["Unknown-AS"])):
        assert not TR.already_pushed(new, seen, 200.0)
    assert not TR.already_pushed(_sig(_scan((22,), ["a"]), ["Microsoft"]), seen, 100.0 + TR.MERGE_SEC)


def test_signature_without_facets_is_unchanged():
    # Red if: the DROP signature format changes (everything pushed in the last 6 h is re-pushed at deploy)
    drop = {"kind": "outbound_contact_with_spamhaus_drop_network", "details": {"client_ip": "10.0.1.50", "port": 1}}
    assert len(json.loads(TR.merge_signature(drop, "real", "10.0.1.0/24", {}))) == 3


# ---------------------------------------------------------------- occurrence cycles

def test_old_spell_active_does_not_stick_to_new_spell(home):
    # Red if: the previous occurrence's active carries over to this one's "unsure" → an extra "recovered" after it goes away
    queue(home, now=1000.0)
    TR.process(home, agent=agent_of("real"), sender=spy(), run=fake_run, now=1000.0)
    qf = queue(home, now=90000.0)                      # reappears after recovery: new cycle
    assert json.loads(qf.read_text())["incidents"][0]["first_seen"] == 90000.0
    TR.process(home, agent=agent_of("uncertain"), sender=spy(), run=fake_run, now=90000.0)
    (dec,) = json.loads((home / "state" / "triage-decisions.json").read_text()).values()
    assert dec["level"] == "passive" and dec["since"] == 90000.0


@pytest.mark.parametrize("prev_at,level", [(500.0, "passive"), (90000.0, "active")])
def test_legacy_decision_without_since_sticks_only_within_spell(home, prev_at, level):
    # Red if: an active record from before deployment carries over to an event after it
    qf = queue(home, now=90000.0)
    key = json.loads(qf.read_text())["incidents"][0]["key"]
    (home / "state" / "triage-decisions.json").write_text(
        json.dumps({key: {"pushed": True, "level": "active", "at": prev_at}}))
    TR.process(home, agent=agent_of("uncertain"), sender=spy(), run=fake_run, now=90000.0)
    assert json.loads((home / "state" / "triage-decisions.json").read_text())[key]["level"] == level


def test_recovery_ignores_decision_from_earlier_spell(home):
    # Red if: the new round vanishes before being judged and the previous push record is used to send "recovered"
    _, state = BN.dispatch([SSH], {}, settings(home), 1000.0, sender=spy())
    (key,) = state["incidents"]
    dfile = home / "state" / "triage-decisions.json"
    s = spy()
    cfg = settings(home, recovery_quiet_seconds=0)
    for old in ({"since": 5.0}, {"at": 5.0}):                       # previous round's, with or without since: not recognised
        dfile.write_text(json.dumps({key: {"pushed": True, "level": "active", **old}}))
        BN.dispatch([], state, cfg, 1300.0, sender=s)
        assert s.sent == []
    dfile.write_text(json.dumps({key: {"pushed": True, "level": "active", "since": 1000.0}}))
    BN.dispatch([], state, cfg, 1300.0, sender=s)
    assert len(s.sent) == 1


def test_recovery_follows_decision_under_legacy_key(home):
    # Red if: for an event whose key moved at deploy, the push record under the old key isn't found → recovery notice silently lost
    state = {"incidents": {"new": {"notified": True, "migrated_from": "old", "alert": SSH, "consecutive": 1,
                                   "last_seen": 1000.0, "last_sent": 1000.0}}}
    (home / "state" / "triage-decisions.json").write_text(json.dumps({"old": {"pushed": True}}))
    s = spy()
    BN.dispatch([], state, settings(home, recovery_quiet_seconds=0), 1300.0, sender=s)
    assert len(s.sent) == 1
