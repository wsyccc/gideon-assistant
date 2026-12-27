# -*- coding: utf-8 -*-
"""The friday dispatcher's "needs Alex" reminders go out via server.

Fault: `notify.owner_push` only runs on server / mac / rusty, on friday it was rejected → no reminder, just a notify_human_failed line,
the accumulated unsent ones flooded out one by one once fixed, and "waiting on a prerequisite" items were pushed as needing Alex.
Red if: it runs locally although this host isn't in runs_on (forwarding removed), an ssh failure counts as delivered, resend doesn't dedupe / check the item is still stuck / sends one by one,
or waiting items are still judged "needs Alex". Fake runners throughout, no network. Push texts and parsed block texts are Chinese by design.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from gideon import notifyclient as NC
from gideon.dev import backlog as B
from gideon.dev import dispatch as D
from gideon.dev import selfheal as SH
from tests import test_dispatch as TD

env = TD.env


def _reg(runs_on=("server", "mac", "rusty"), ssh=None):
    ssh = {"server": "server-remote", "mac": "mac-box", "rusty": "rusty-box", "friday": "friday"} if ssh is None else ssh
    return SimpleNamespace(
        capability=lambda cid: SimpleNamespace(runs_on=list(runs_on)) if cid == NC.CAP_ID else None,
        machines=[SimpleNamespace(id=k, ssh=v) for k, v in ssh.items()])


# ---------- forwarding criteria ----------

def test_friday_forwards_to_server_gateway():
    assert NC.forward_alias("friday", reg=_reg()) == "server-remote"          # red: no forwarding → empty string → runs locally → rejected


@pytest.mark.parametrize("host", ["server", "mac", "rusty"])
def test_hosts_in_runs_on_run_locally(host):
    assert NC.forward_alias(host, reg=_reg()) == ""


def test_no_ssh_alias_or_unknown_host_never_guesses():
    assert NC.forward_alias("friday", reg=_reg(ssh={"friday": "friday"})) == ""     # nothing to forward to: reject locally as before, ⛔ guess a machine
    assert NC.forward_alias("friday", reg=SimpleNamespace(capability=lambda c: None, machines=[])) == ""


def test_forward_prefers_server_over_other_hosts():
    assert NC.forward_alias("friday", reg=_reg(runs_on=("mac", "server"))) == "server-remote"


# ---------- remote command and result ----------

class Runner:
    def __init__(self, rc=0, out="", exc=None):
        self.rc, self.out, self.exc, self.calls = rc, out, exc, []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.exc:
            raise self.exc
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr="")


OK = json.dumps({"status": "succeeded", "capability": NC.CAP_ID, "receipt": {"result": {"deliveries": [1]}}}, indent=2)   # `gideon run` prints indented multi-line JSON


def test_push_via_server_builds_remote_command_and_reads_status():
    r = Runner(0, "noise\n" + OK)
    res = {}
    st = NC.push_via_server("server-remote", {"title": "标题 'q'", "body": "a\nb", "category": "dispatch"}, "rid-1",
                            run=r, result=res)
    assert st == "succeeded" and res == {"deliveries": [1]}
    argv, kw = r.calls[0]
    assert argv[0] == "ssh" and "BatchMode=yes" in argv and argv[-2] == "server-remote"
    cmd = argv[-1]
    assert "bin/gideon run notify.owner_push" in cmd and "--request-id rid-1" in cmd and "category=dispatch" in cmd
    assert "'title=标题 '\"'\"'q'\"'\"''" in cmd and kw["stdin"] == subprocess.DEVNULL        # quotes / newlines don't break the command


def test_ssh_transport_failure_is_failed_not_sent():
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(255)) == "failed"          # red: counted as delivered → reminder lost forever
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(exc=OSError("x"))) == "failed"


def test_timeout_and_garbage_are_unknown_never_resent():
    assert NC.push_via_server("s", {"title": "t"}, "r",
                              run=Runner(exc=subprocess.TimeoutExpired("ssh", 1))) == "unknown"
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(0, "")) == "unknown"


def test_multiline_json_with_noise_before_and_braces_in_text():
    j = json.dumps({"status": "failed", "message": "{x}\n{y", "receipt": {"result": {}}}, indent=1)
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(1, "warn {a}\n" + j + "\n")) == "failed"
    assert NC._last_json("noise\n" + OK + "\n")["status"] == "succeeded"          # red: parsing line by line → unreadable → unknown
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(0, "noise\n" + OK)) == "succeeded"


def test_remote_rejected_is_not_a_success(capsys):
    j = json.dumps({"status": "rejected", "message": "x runs on server only"}, indent=2)
    assert NC.push_via_server("s", {"title": "t"}, "r", run=Runner(1, j)) == "rejected"
    assert "Push not executed" in capsys.readouterr().out


def test_dispatch_session_marker_travels_to_server_dry_run_guard():
    r = Runner(0, OK)
    NC.push_via_server("s", {"title": "t"}, "r", run=r, env={"GIDEON_DISPATCH_SESSION": "abc"})
    assert "GIDEON_DISPATCH_SESSION=abc bin/gideon run" in r.calls[0][0][-1]


def test_push_forwards_text_only_and_never_runs_executor_locally(monkeypatch):
    r = Runner(0, OK)
    monkeypatch.setattr("gideon.core.executor.Executor", lambda *a, **k: pytest.fail("the executor must not run locally"))
    st = NC.push("t", "b", "dispatch", "rid-2", images=[("/x.png", "c")], evidence_files=["/y.png"], force=True,
                 run=r, alias="server-remote")
    assert st == "succeeded"
    cmd = r.calls[0][0][-1]
    assert "images=" not in cmd and "evidence_files=" not in cmd and "force=true" in cmd
    assert NC.push("t", "b", "dispatch", "rid-3", run=r, alias="server-remote") == "succeeded"


# ---------- waiting on a prerequisite doesn't need Alex ----------

# Chinese by design: block texts are parsed by waiting_on.
D2852 = ("前置没清完,本条无法开做:poolclient.LEGACY_IMPORTERS 还剩 4 个文件 —— agy.py(bl-b59399de open)、"
         "quota.py(bl-7668ccdb blocked,等号池仓 model_accounts#2 给 HTTP 转录入口)。四条都 done 后再 reopen 本条")


def test_waiting_on_other_ticket_or_repo_is_not_a_human_ask():
    assert SH.waiting_on(D2852)
    assert SH.waiting_on("block:依赖 bl-12345678 先落地")
    assert SH.waiting_on("bl-12345678 做完后再接着做")
    assert SH.waiting_on("等号池仓 model_accounts 给转录入口")


@pytest.mark.parametrize("text", [
    "等实测:下次充电时看 Elsa 私信",                                  # waiting for a real event: judged separately
    "依赖 bl-12345678,另外需要 Alex 登录授权",                         # same paragraph names Alex / a hard human step → report
    "要把端口暴露到公网,需要 Alex 拍板",
    "磁盘满了",
])
def test_waiting_does_not_swallow_real_human_asks(text):
    assert SH.waiting_on(text) == ""


def test_decide_hands_off_waiting_instead_of_pushing_alex(tmp_path):
    led = SH.Ledger(tmp_path)
    d = SH.decide("bl-d2852bce", D2852, led)
    assert d.action == "handoff" and d.kind == SH.WAIT                  # red: judged human → pushed to Alex
    assert SH.decide("bl-x", "要把端口暴露到公网,需要 Alex 拍板", led).action == "human"


# ---------- resend: dedupe / only still-stuck / merged into one ----------

def _blocked(e, title, text="block:要 Alex 登录授权"):
    it = e.bl.add(title, auto=True)
    e.bl.transition(it.id, "start", "")
    e.bl.transition(it.id, "block", text.removeprefix("block:"))
    return it


def _row(it, ask="登录后说一声"):
    return {"item": it.id, "fid": f"{it.id}:human:aa", "head": f"{it.id}「{it.title}」卡住了,要你看",
            "body": f"结论:要你看一眼\n要你做什么:{ask}"}


def test_flush_merges_many_rows_into_one_message_and_dedupes(env, monkeypatch):
    a, b, c = (_blocked(env, t) for t in ("item A", "item B", "item C"))
    led = D.SH.Ledger(env.cfg.parent / "state")
    for it in (a, b, c, a, b, a):                                        # the same item accumulated repeatedly
        led.unsent_add(it.id, f"{it.id}:human:aa", f"{it.id}「{it.title}」卡住了,要你看", "要你做什么:登录后说一声")
    sent = []
    monkeypatch.setattr(D.R, "push_passive", lambda t, b_, category="x": sent.append((t, b_)) or "")
    assert D.flush_unsent(led, env.bl) == 3
    assert len(sent) == 1                                                # red: sent one by one → 6
    head, body = sent[0]
    assert "3 单" in head and all(it.id in body for it in (a, b, c)) and body.count("• ") == 3
    assert led.unsent_all() == [] and all(led.get(f"{it.id}:human:aa").get("reported") for it in (a, b, c))


def test_flush_drops_rows_no_longer_stuck_or_only_waiting(env, monkeypatch):
    stuck = _blocked(env, "still stuck")
    done = env.bl.add("already done", auto=True)
    env.bl.transition(done.id, "start", "")
    env.bl.transition(done.id, "block", "x")
    env.bl.transition(done.id, "reopen", "")
    waiting = _blocked(env, "waiting on a prerequisite", D2852)
    led = D.SH.Ledger(env.cfg.parent / "state")
    for it in (stuck, done, waiting):
        led.unsent_add(it.id, f"{it.id}:human:aa", f"{it.id}「{it.title}」卡住了,要你看", "要你做什么:去看")
    sent = []
    monkeypatch.setattr(D.R, "push_passive", lambda t, b_, category="x": sent.append((t, b_)) or "")
    assert D.flush_unsent(led, env.bl) == 1
    assert sent[0][0].startswith(stuck.id)                               # only one left: sent as is, not a digest
    assert led.unsent_all() == []                                        # dropped ones no longer take up slots


def test_flush_keeps_rows_when_push_still_fails(env, monkeypatch):
    a, b = _blocked(env, "item A"), _blocked(env, "item B")
    led = D.SH.Ledger(env.cfg.parent / "state")
    for it in (a, b, a):
        led.unsent_add(it.id, f"{it.id}:human:aa", "h", "b")
    monkeypatch.setattr(D.R, "push_passive", lambda t, b_, category="x": "推送未成功:failed")
    assert D.flush_unsent(led, env.bl) == 0
    assert sorted(r["item"] for r in led.unsent_all()) == sorted([a.id, b.id])      # kept after dedup, retried next tick
    assert not led.get(f"{a.id}:human:aa").get("reported")


def test_flush_unreadable_backlog_still_sends(env, monkeypatch):
    a = _blocked(env, "item A")
    led = D.SH.Ledger(env.cfg.parent / "state")
    led.unsent_add(a.id, f"{a.id}:human:aa", "h", "b")
    boom = SimpleNamespace(read_back=lambda i: (_ for _ in ()).throw(OSError("db")), get=lambda i: (_ for _ in ()).throw(OSError("db")))
    sent = []
    monkeypatch.setattr(D.R, "push_passive", lambda t, b_, category="x": sent.append(t) or "")
    assert D.flush_unsent(led, boom) == 1 and sent == ["h"]              # if the item can't be read, over-report rather than miss


def test_digest_caps_lines_and_length():
    rows = [{"item": f"bl-{i:08x}", "body": "要你做什么:" + "很长的说明" * 40} for i in range(9)]
    head, body = D.unsent_digest(rows, {r["item"]: "标题" * 30 for r in rows})
    assert "9 单" in head and body.count("• ") == D.UNSENT_LINES_MAX + 1 and "另有 3 单" in body
    assert all(len(ln) <= D.UNSENT_LINE_MAX + 2 for ln in body.split("\n")[:-1]) and len(body) < 900


def test_flush_keeps_doing_parked_item(env, monkeypatch):
    # a park item that failed verification before the session could block is still doing, i.e. stuck → don't drop as "no longer stuck" (red: only blocked counts)
    it = env.bl.add("failed verification", auto=True)
    env.bl.transition(it.id, "start", "")
    led = D.SH.Ledger(env.cfg.parent / "state")
    led.unsent_add(it.id, f"{it.id}:human:aa", "h", "b")
    sent = []
    monkeypatch.setattr(D.R, "push_passive", lambda t, b_, category="x": sent.append(t) or "")
    assert D.flush_unsent(led, env.bl) == 1 and sent == ["h"]
