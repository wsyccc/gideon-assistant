# -*- coding: utf-8 -*-
"""Public MCP one-tap kill + daily public probe. State / notifications / cards / probes are all faked; the 403 readback test uses a real http.server loopback."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.mcpgw import alertflow as AF, daily, killswitch as KS
from gideon.mcpgw import server as S
from gideon.mcpgw import tools as T
from gideon.mcpgw.state import State
from tests.test_mcpgw import Clock, make


def ctx_for(st, port=1, req=None):
    cfg = S.load_config()
    cfg["server"].update(bind="127.0.0.1", port=port)
    return SimpleNamespace(mcpgw_state=st, mcpgw_cfg=cfg, mcpgw_req=req, principal="feishu_system:on_x")


@pytest.fixture
def live(tmp_path):
    gw, st, *_ = make(tmp_path)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], st
    srv.shutdown()
    srv.server_close()


def test_kill_capability_reads_back_403_from_running_gateway(live):
    # Fails if: kill does not write the flag / readback does not hit the real gateway / gateway does not honor the flag (403)
    port, st = live
    ctx = ctx_for(st, port)
    assert KS.local_status(ctx.mcpgw_cfg) == 401          # Before kill: unauthorized 401
    res = KS.kill({}, ctx)
    ok, ev = KS.verify_kill({}, res, ctx)
    assert res == {"killed": True, "http": 403} and ok and ev == {"killed": True, "http": 403, "serving": True}
    assert any(json.loads(x).get("ev") == "kill_on" for x in st.audit_path.read_text().splitlines())


def test_verify_rejects_gateway_still_answering_401(tmp_path):
    # Fails if: flag written but the gateway still answers 401 (flag not honored) is also reported as closed
    st = State(tmp_path / "st")
    ctx = ctx_for(st, req=lambda base: 401)
    ok, ev = KS.verify_kill({}, KS.kill({}, ctx), ctx)
    assert not ok and ev["http"] == 401


def test_verify_rejects_missing_flag_even_if_gateway_down(tmp_path):
    # Fails if: readback checks only HTTP, not the on-disk flag (flag deleted / never written still reports closed)
    st = State(tmp_path / "st")
    ctx = ctx_for(st, req=lambda base: KS.NOT_LISTENING)
    ok, ev = KS.verify_kill({}, {}, ctx)
    assert not ok and ev == {"killed": False, "http": 0, "serving": False}
    KS.kill({}, ctx)
    assert KS.verify_kill({}, {}, ctx)[0]                 # Gateway not running + flag present = closed


def test_timeout_or_reset_is_not_treated_as_closed(tmp_path):
    # Fails if: timeout / connection reset (gateway may still be serving) is treated as "not running = closed" and reported as success
    st = State(tmp_path / "st")
    ctx = ctx_for(st, req=lambda base: KS.UNREACHABLE)
    ok, ev = KS.verify_kill({}, KS.kill({}, ctx), ctx)
    assert not ok and ev["http"] == KS.UNREACHABLE and not ev["serving"]


def test_http_classifies_refused_vs_timeout():
    # Fails if: connection refused and timeout are indistinguishable (same code)
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                             # Closed -> connections to this port are refused
    assert KS._http(f"http://127.0.0.1:{port}") == KS.NOT_LISTENING
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)                                         # listen without accept / reply -> read timeout
    try:
        assert KS._http(f"http://127.0.0.1:{srv.getsockname()[1]}", timeout=0.3) == KS.UNREACHABLE
    finally:
        srv.close()


def test_card_has_only_kill_button_never_resume():
    # Fails if: a "resume" button appears on the card (one-tap reopening from the phone), or the button value changed (callback would not recognize it)
    for card in (KS.kill_card("x"), KS.result_card("succeeded", {"serving": True}), KS.result_card("unknown", {})):
        btns = [b for e in card["elements"] if e["tag"] == "action" for b in e["actions"]]
        assert [b["value"] for b in btns] == [{"mcpgw": "kill"}]


def test_mcpgw_caps_forbidden_on_public_gateway():
    # Fails if: mcpgw.* can be configured into the public allowlist (external clients could touch the kill flag)
    assert any("mcpgw.kill".startswith(f) for f in T.FORBIDDEN_CAPS)
    assert C.load().capability("mcpgw.kill").kind == "write"


class Sent:
    def __init__(self, status="succeeded"):
        self.status, self.pushes, self.cards = status, [], []

    def push(self, t, b):
        self.pushes.append((t, b))
        return self.status

    def send(self, card, key):
        self.cards.append((card, key))
        return "om_1"


def cfg_live(on=True):
    cfg = S.load_config()
    cfg["probe"] = {"public_live": on}
    return cfg


def test_daily_skips_without_push_before_launch(tmp_path):
    # Fails if: probing / alerting Alex while the entry is not live yet (daily false alarms before launch)
    st, s = State(tmp_path / "st"), Sent()
    rc = daily.run(cfg_live(False), st, prober=lambda *a, **k: 1 / 0, push=s.push, send=s.send)
    assert rc == 0 and s.pushes == [] and s.cards == []
    assert json.loads((st.root / "probe-daily.json").read_text())["skipped"]


def test_daily_pass_is_silent_and_uses_expect_closed_when_killed(tmp_path):
    # Fails if: alerting when everything passes / not probing the "all 403" checklist while the kill switch is on
    st, s, seen = State(tmp_path / "st"), Sent(), []

    def prober(base, expect_closed=False, token=None):
        seen.append((base, expect_closed))
        return [("a", True, "")]
    assert daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send) == 0
    st.set_kill(True)
    assert daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send) == 0
    assert seen == [("https://gideon.home.example", False), ("https://gideon.home.example", True)] and s.pushes == []


def test_daily_failure_pushes_alex_with_kill_card(tmp_path):
    # Fails if: failed probe does not push / push does not name the failed item / kill card not attached / rc 0 when the push failed
    st, s = State(tmp_path / "st"), Sent()
    res = [("unauthorized /mcp -> 401", False, "status=200"), ("b", True, "")]
    assert daily.run(cfg_live(), st, prober=lambda *a, **k: res, push=s.push, send=s.send) == 0
    (title, body), = s.pushes
    assert "探测" in title and "unauthorized /mcp -> 401" in body and "1/2" in body
    (card, key), = s.cards
    assert [b["value"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"]] == [{"mcpgw": "kill"}]
    assert json.loads((st.root / "probe-daily.json").read_text())["fails"] == ["unauthorized /mcp -> 401"]
    s2 = Sent("unknown")
    assert daily.run(cfg_live(), st, prober=lambda *a, **k: res, push=s2.push, send=s2.send) == 1


def test_daily_card_failure_does_not_block_push(tmp_path):
    # Fails if: a card that cannot be sent takes the push / exit code down with it
    st, s = State(tmp_path / "st"), Sent()
    rc = daily.run(cfg_live(), st, prober=lambda *a, **k: [("x", False, "")], push=s.push, send=lambda *a: 1 / 0)
    assert rc == 0 and len(s.pushes) == 1


def test_send_card_is_dry_run_in_dev_session(monkeypatch):
    # Fails if: a dev session sends a real Lark card without real (disturbing Alex)
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "x")
    assert KS.send_card(KS.kill_card(), "k") == ""


def test_daily_cron_registered_on_server():
    # Fails if: cron job mcp-probe not registered / not on server / command not via bin/gideon-mcp
    # (bin/gideon-python -m gideon.mcpgw.cli cannot find the gideon module under the main-repo cron (rc=1 observed); bin/gideon-mcp sets PYTHONPATH itself)
    from gideon.dev import deploy as D
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    svs = {s.id: s for s in D.load_services(root)}
    sv = svs["mcp-probe"]
    assert sv.host == "server" and sv.kind == "cron" and sv.command.split("#")[0].split() == ["bin/gideon-mcp", "probe-daily"]
    assert svs["public-mcp"].script == "bin/gideon-mcp"     # The resident service also goes through bin/gideon-mcp (args serve in ecosystem)
    assert 'PYTHONPATH="$ROOT/src' in (root / "bin" / "gideon-mcp").read_text()


@pytest.mark.parametrize("exc", ["urlerror-timeout", "reset"])
def test_http_connect_timeout_and_reset_are_unreachable(monkeypatch, exc):
    # Fails if: a connect-phase timeout (URLError wrapping timeout) or connection reset is treated as "refused = not running"
    import urllib.error
    import urllib.request

    def boom(*a, **k):
        raise urllib.error.URLError(TimeoutError("timed out")) if exc == "urlerror-timeout" else ConnectionResetError()
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, *a, **k: boom())
    assert KS._http("http://127.0.0.1:9") == KS.UNREACHABLE


def test_daily_push_crash_still_sends_card_and_body_has_fallback_command(tmp_path):
    # Fails if: a push exception prevents the kill card / rc 0; the push body lacks the fallback kill command outside the card
    st, s = State(tmp_path / "st"), Sent()
    rc = daily.run(cfg_live(), st, prober=lambda *a, **k: [("x", False, "")], push=lambda t, b: 1 / 0, send=s.send)
    assert rc == 1 and len(s.cards) == 1 and "bin/gideon-mcp kill" in s.cards[0][0]["elements"][0]["text"]["content"]


class _FS:
    def __init__(self, tok=None):
        self.tok = tok

    def token(self):
        if self.tok:
            raise self.tok
        return "t"


def test_alert_send_is_one_card_with_plain_body_and_no_separate_push(monkeypatch):
    # Fails if: a gateway alert also sends a separate push (Alex gets two for one event) / the card has no plain-language body / an unsendable card is swallowed without bookkeeping
    from gideon import notifyclient
    from gideon.mcpgw import cli
    pushes, cards = [], []
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: pushes.append(a) or "succeeded")
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: cards.append((card, key)) or "om")
    body = S.Alerter.text("「Grok」申请接入 Gideon 公网入口", "它还没有任何权限。", "照常授权。")
    cli._alert_send("[MCP 入口] 「Grok」申请接入 Gideon 公网入口", body)
    assert pushes == [] and len(cards) == 1
    content = json.dumps(cards[0][0], ensure_ascii=False)
    assert "结论:「Grok」申请接入" in content and "要你做什么:照常授权" in content


def test_alert_fallback_push_only_when_card_definitely_not_sent(monkeypatch):
    # Fails if: definitely not sent (Feishu rejected / token fetch failed / config read failed) without fallback -> alert lost;
    #          network error / bad response body during send (Feishu may have accepted it) but still falling back -> two messages for one event
    from gideon.connectors.feishu import FeishuError
    from gideon.mcpgw import cli
    body = S.Alerter.text("t", "x", "不用你做")
    fb = []

    def push(t, b, c, rid=None, force=False):
        fb.append((t, b, c))
        return "succeeded"

    def raising(e):
        def f(*a, **k):
            raise e
        return f
    rejected = FeishuError("POST failed: code=230001")
    rejected.api = True
    proxy502 = FeishuError("POST /im/v1/messages  failed: code=-1 HTTP 502")      # The connector does not tag non-Feishu business codes as api
    proxyjson = FeishuError("POST /im/v1/messages  failed: code=502 Bad Gateway")

    def sent_ok(card, key, **k):
        return "om"
    bark, text = KS.ALERT_BARK_CATEGORY, KS.ALERT_FALLBACK_CATEGORY
    cases = [  # (alex_target, send_card, fallback category (None = no fallback))
        (raising(KeyError("netsec.risk")), sent_ok, bark),                     # Config read fails: Feishu itself unusable -> Bark only
        (lambda: (_FS(FeishuError("network error: URLError")), None), sent_ok, bark),  # Token exchange fails: nothing sent yet, Feishu unusable -> Bark
        (lambda: (_FS(), None), raising(rejected), text),                       # Feishu explicitly rejects this card (Feishu is reachable) -> Feishu text
        (lambda: (_FS(), None), raising(FeishuError("network error: TimeoutError")), None),
        (lambda: (_FS(), None), raising(json.JSONDecodeError("bad", "", 0)), None),
        (lambda: (_FS(), None), raising(proxy502), None),                       # Reverse proxy non-JSON error (code=-1): Feishu may have accepted it
        (lambda: (_FS(), None), raising(proxyjson), None),                      # Reverse proxy returns JSON {"code": 502}
    ]
    for tgt, send, want in cases:
        monkeypatch.setattr(KS, "alex_target", tgt)
        monkeypatch.setattr(KS, "send_card", send)
        fb.clear()
        if want:
            cli._alert_send("t", body, push=push)
            assert len(fb) == 1 and fb[0][2] == want and "bin/gideon-mcp kill" in fb[0][1]
        else:
            with pytest.raises(Exception):
                cli._alert_send("t", body, push=push)
            assert fb == []
    monkeypatch.setattr(KS, "alex_target", raising(KeyError("x")))
    with pytest.raises(RuntimeError):                            # Push failed too: raise back to Alerter for bookkeeping
        cli._alert_send("t", body, push=lambda *a, **k: "failed")


def test_serve_drains_queued_alerts_on_stop(monkeypatch, tmp_path):
    # Fails if: alerts already queued are dropped when pm2 stops / restarts the gateway (daemon thread dies with the process)
    from gideon.mcpgw import cli
    sent = []

    class Srv:
        def serve_forever(self):
            gw.alert("k", "t", "b", "不用你做")
            raise KeyboardInterrupt          # pm2 sends SIGINT first

        def server_close(self):
            pass

    alerter = S.Alerter(lambda t, b, rid, **k: (__import__("time").sleep(0.3), sent.append(t)))
    gw = SimpleNamespace(alert=alerter, drain=lambda timeout: S.Gateway.drain(SimpleNamespace(_busy=0, alert=alerter), timeout))
    monkeypatch.setattr(cli, "build_gateway", lambda st=None, pw_file=None: (gw, {"server": {"bind": "127.0.0.1", "port": 1}}))
    monkeypatch.setattr(S, "make_http_server", lambda *a: Srv())
    monkeypatch.setattr(cli, "State", lambda: SimpleNamespace(killed=lambda: False, migrate_profiles=lambda: False))
    with pytest.raises(KeyboardInterrupt):
        cli.main(["serve"])
    assert sent == ["[MCP 入口] t"]


def test_gateway_drain_waits_for_inflight_request_before_flushing(tmp_path):
    # Fails if: exit waits only for the queue, not in-flight requests -> alerts produced by request threads after flush are lost with the process
    import time
    sent = []
    gw, *_ = make(tmp_path)
    gw.alert = S.Alerter(lambda t, b, rid, **k: sent.append(t), now=gw.now)
    orig = gw._handle

    def slow(r):
        time.sleep(0.3)
        return orig(r)
    gw._handle = slow
    th = threading.Thread(target=lambda: gw.handle(S.Req("POST", "/oauth/register", {"content-type": "application/json"},
                                                         json.dumps({"client_name": "Grok", "redirect_uris": ["https://grok.example.com/cb"]}).encode(),
                                                         "203.0.113.5")))
    th.start()
    time.sleep(0.05)
    assert gw.drain(5)
    assert len(sent) == 1
    th.join()


def test_local_readback_ignores_http_proxy_env(live, monkeypatch):
    # Fails if: readback goes through http_proxy (a proxy answering 403 for the LAN would be taken as gateway closed)
    port, st = live
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")      # Points at a port nobody listens on: going through the proxy makes it undecidable
    monkeypatch.setenv("no_proxy", "")
    assert KS._http(f"http://127.0.0.1:{port}") == 401


def test_concurrent_kill_writes_do_not_collide(tmp_path):
    # Fails if: write_private temp file name contains only the pid, so two threads in one process calling set_kill concurrently clash (os.replace FileNotFoundError)
    st = State(tmp_path / "st")
    errs = []

    def go():
        try:
            for _ in range(200):
                st.set_kill(True)
        except Exception as e:
            errs.append(e)
    ths = [threading.Thread(target=go) for _ in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert errs == [] and st.killed()


def test_kill_and_resume_serialized_by_cross_process_lock(tmp_path):
    # Fails if: set_kill does not take kill.lock (a kill landing between resume writing its time and deleting the flag would be deleted)
    import fcntl
    import os
    st = State(tmp_path / "st")
    st.set_kill(True)
    fd = os.open(st.root / "kill.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)                 # Simulate another process holding the lock
    done = []
    th = threading.Thread(target=lambda: (st.set_kill(False), done.append(1)))
    th.start()
    th.join(0.3)
    assert done == [] and st.killed()              # Blocked by the lock, not reopened yet
    os.close(fd)
    th.join(5)
    assert done == [1] and not st.killed()


def test_conditional_kill_refuses_after_newer_resume_atomically(tmp_path):
    # Fails if: recovery / queued clicks ignore "someone resumed after the click" (overriding the newer resume) / resume does not record its time / an emergency kill at the same instant is rejected
    clock = SimpleNamespace(t=1000.0)
    st = State(tmp_path / "st", now=lambda: clock.t)
    ns = 10**9
    assert st.set_kill(True, unless_resumed_after=999 * ns) and st.killed()      # Never resumed: close
    clock.t = 1005.0
    st.set_kill(False)                                                          # Resume at 1005 s
    assert st.resumed_at_ns() == 1005 * ns
    assert not st.set_kill(True, unless_resumed_after=1000 * ns) and not st.killed()   # Click at 1000 s: superseded, do not close
    assert st.set_kill(True, unless_resumed_after=1005 * ns) and st.killed()           # Same instant: emergency kill is not rejected
    assert st.set_kill(True, unless_resumed_after=1006 * ns) and st.killed()           # Click after the resume: close


def test_kill_handler_param_superseded_is_before_effect(tmp_path):
    # Fails if: when superseded by resume the handler still writes the flag / does not raise BeforeEffectError (executor would record unknown or succeeded)
    from gideon.core.executor import BeforeEffectError
    st = State(tmp_path / "st")
    st.set_kill(True)
    st.set_kill(False)
    ctx = ctx_for(st, req=lambda base: 401)
    with pytest.raises(BeforeEffectError) as ei:
        KS.kill({"if_not_resumed_since": 1}, ctx)
    assert KS.SUPERSEDED_MARK in str(ei.value) and not st.killed()
    assert KS.kill({}, ctx)["killed"]                                           # Button click (no params) still closes


def test_drain_waits_for_accepted_connection_still_sending_headers(tmp_path):
    # Fails if: drain counts only requests that reached Gateway.handle -> connections accepted but still reading headers are ignored,
    #          the process exits first, and that registration and its alert are lost
    import socket
    import time
    sent = []
    gw, *_ = make(tmp_path)
    gw.alert = S.Alerter(lambda t, b, rid, **k: sent.append(t), now=gw.now)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    body = json.dumps({"client_name": "Grok", "redirect_uris": ["https://grok.example.com/cb"]}).encode()
    c = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5)
    try:
        c.sendall(b"POST /oauth/register HTTP/1.1\r\nHost: x\r\n")
        time.sleep(0.2)
        res = {}
        d = threading.Thread(target=lambda: res.setdefault("ok", gw.drain(5)))
        d.start()
        time.sleep(0.3)
        assert d.is_alive()                     # Still waiting for this connection
        c.sendall(b"Content-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        assert b" 201 " in c.recv(4096)
        d.join(6)
        assert res.get("ok") is True and len(sent) == 1
    finally:
        c.close()
        srv.shutdown()
        srv.server_close()


def test_alert_journal_survives_any_exit_and_replay_reuses_rid(tmp_path):
    # Fails if: queued alerts live only in memory -> lost however the process exits (drain timeout / killed / enqueued after exit);
    #          or replay changes the rid (Feishu dedup would not recognize it -> one extra for a half-sent message); or attempted ones stay in the journal and replay forever
    import time
    release, sent = threading.Event(), []

    def slow(t, b, rid, **k):
        release.wait(5)
        sent.append((t, rid))
    pf = tmp_path / "alerts_pending.json"
    a = S.Alerter(slow, pending_file=pf)
    assert a.replay() == 0                            # Take over the journal (acquire the lock)
    for k in ("a", "b", "c"):
        a(k, k, "x", "不用你做")
    time.sleep(0.1)                                   # Worker took a and is stuck sending - the process "dies" now
    journal = json.loads(pf.read_text())
    assert sorted(v["t"] for v in journal.values()) == ["[MCP 入口] a", "[MCP 入口] b", "[MCP 入口] c"]
    assert oct(pf.stat().st_mode & 0o777) == "0o600"
    sent2 = []
    a.close()                                                                       # Old process exits (releases the lock)
    b = S.Alerter(lambda t, body, rid, **k: sent2.append((t, rid)), pending_file=pf)    # Next startup
    assert b.replay() == 3 and b.flush(5)
    assert sorted(sent2) == sorted((v["t"], k) for k, v in journal.items())        # Replayed with the original rid
    assert not pf.exists()                                                          # Leaves the journal once attempted
    b.close()
    c = S.Alerter(lambda t, body, rid, **k: sent2.append(t), pending_file=pf)
    assert c.replay() == 0
    c.close()
    release.set()
    assert a.flush(5)


def test_alert_send_uses_rid_as_lark_dedupe_key_and_push_request_id(monkeypatch):
    # Fails if: card key / fallback push request_id not pinned to rid -> restart replay sends an extra one
    from gideon.mcpgw import cli
    keys, rids = [], []
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: keys.append(key) or "om")
    cli._alert_send("t", S.Alerter.text("t", "x", "不用你做"), "r1")
    assert keys == ["mcpgw-alert:r1"]
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: "")      # Response has no message_id: unconfirmed, not counted as sent
    with pytest.raises(RuntimeError):
        cli._alert_send("t", "b", "r9")
    monkeypatch.setattr(KS, "alex_target", lambda: (_ for _ in ()).throw(KeyError("x")))
    cli._alert_send("t", "b", "r1", push=lambda t, b, c, rid=None, force=False: rids.append(rid) or "succeeded")
    assert rids == ["mcpgw-alert-r1-0"]


def test_alert_journal_keeps_failed_sends_for_restart_and_replays_everything(tmp_path):
    # Fails if: a failed send (card failed before sending + fallback push also failed) still leaves the journal -> security alert lost forever; replay takes only the first 100 and overwrites the journal -> the rest lost;
    #          failures replayed forever
    pf = tmp_path / "alerts_pending.json"
    a = S.Alerter(lambda t, b, rid, **k: 1 / 0, pending_file=pf, retry_s=(9999, 9999))
    a.replay()
    a("k", "t", "x", "不用你做")
    assert a.flush(5) and [v["tries"] for v in json.loads(pf.read_text()).values()] == [1]
    a.close()
    for n in (2, 3):                                     # One replay per startup; give up after the 3rd failure
        b = S.Alerter(lambda t, b, rid, **k: 1 / 0, pending_file=pf, retry_s=(9999, 9999))
        assert b.replay() == 1 and b.flush(5)
        b.close()
    assert not pf.exists()
    big = {f"r{i}": {"t": f"t{i}", "b": "x", "tries": 0, "via": ""} for i in range(150)}
    pf.write_text(json.dumps(big))
    got = []
    c = S.Alerter(lambda t, b, rid, **k: got.append(rid), pending_file=pf)
    assert c.replay() == 150 and c.flush(10) and sorted(got) == sorted(big) and not pf.exists()
    c.close()


def test_alert_switched_to_push_replays_via_push_only(monkeypatch, tmp_path):
    # Fails if: card rejected -> fallback push succeeded -> exit before leaving the journal; restart replay tries the card again first (succeeds this time) -> two messages for one event.
    #          Before switching to push, record via=push; replay then uses push only (same request_id, executor treats it as a replay)
    from gideon.connectors.feishu import FeishuError
    from gideon.mcpgw import cli
    rejected = FeishuError("POST failed: code=230001")
    rejected.api = True
    cards, pushes = [], []
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))

    def card_rejected(card, key, **k):
        raise rejected
    monkeypatch.setattr(KS, "send_card", card_rejected)

    def push_then_die(t, b, c, rid=None, force=False):
        pushes.append(rid)
        raise SystemExit("process exits before leaving the journal")
    pf = tmp_path / "alerts_pending.json"
    a = S.Alerter(lambda t, b, rid, **k: cli._alert_send(t, b, rid, push=push_then_die, **k), pending_file=pf, background=False)
    a.replay()
    with pytest.raises(SystemExit):
        a("k", "t", "x", "不用你做")
    a.close()
    assert [(v["s"]["via"], v["s"]["cat"]) for v in json.loads(pf.read_text()).values()] == [("push", KS.ALERT_FALLBACK_CATEGORY)]
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: cards.append(key) or "om")   # The card can be sent this time
    b = S.Alerter(lambda t, b, rid, **k: cli._alert_send(t, b, rid, push=lambda t, b, c, rid=None, force=False: pushes.append(rid) or "succeeded", **k),
                  pending_file=pf)
    assert b.replay() == 1 and b.flush(5)
    assert cards == [] and len(pushes) == 2 and pushes[0] == pushes[1] and not pf.exists()
    b.close()


def test_card_maybe_sent_never_switches_to_push_and_stops_after_dedupe_window(monkeypatch):
    # Fails if: first card send has an unknown result (may have arrived), and on retry a pre-send failure / explicit rejection switches to push -> two;
    #          past Feishu's uuid dedup window, resending with the original uuid -> possibly two
    from gideon.connectors.feishu import FeishuError
    from gideon.mcpgw import cli
    clock = Clock()
    st, pushes, cards = {}, [], []

    def mark(**f):
        st.update(f)

    def push(t, b, c, rid=None, force=False):
        pushes.append(rid)
        return "succeeded"
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))

    def timeout(card, key, **k):
        raise FeishuError("network error: TimeoutError")
    monkeypatch.setattr(KS, "send_card", timeout)
    with pytest.raises(FeishuError):
        cli._alert_send("t", "b", "r1", state=dict(st), mark=mark, push=push, now=clock)
    assert st["card_at"] == clock.t
    rejected = FeishuError("POST failed: code=230001")
    rejected.api = True

    def rej(card, key, **k):
        raise rejected
    monkeypatch.setattr(KS, "send_card", rej)
    with pytest.raises(FeishuError):                       # Explicitly rejected, but the first send may have arrived: do not switch to push
        cli._alert_send("t", "b", "r1", state=dict(st), mark=mark, push=push, now=clock)
    monkeypatch.setattr(KS, "alex_target", lambda: (_ for _ in ()).throw(KeyError("x")))
    with pytest.raises(KeyError):                          # Failed before sending: same
        cli._alert_send("t", "b", "r1", state=dict(st), mark=mark, push=push, now=clock)
    assert pushes == []
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: cards.append(key) or "om")
    clock.t += AF.CARD_DEDUPE_S + 1
    cli._alert_send("t", "b", "r1", state=dict(st), mark=mark, push=push, now=clock)   # Past the window: no resend, and not counted as a failure
    assert cards == [] and pushes == []


def test_push_request_id_advances_only_after_definite_failure_and_mark_failure_aborts(monkeypatch):
    # Fails if: after the push definitely failed, replay still uses the old request_id (executor only returns the old failed receipt, never sends); an unknown result also changes id (would resend);
    #          bookkeeping fails to write yet the push still goes out (restart resends the card on the old channel -> two)
    from gideon.mcpgw import cli
    monkeypatch.setattr(KS, "alex_target", lambda: (_ for _ in ()).throw(KeyError("x")))
    st, rids = {}, []

    def mark(**f):
        st.update(f)

    def push_with(status):
        def push(t, b, c, rid=None, force=False):
            assert force                 # The same alert text recurring after cooldown is a new event: must not be swallowed by the 24h body dedup
            rids.append(rid)
            return status
        return push
    for status in ("failed", "unknown", "succeeded"):
        try:
            cli._alert_send("t", "b", "r1", state=dict(st), mark=mark, push=push_with(status))
        except RuntimeError:
            pass
    assert rids == ["mcpgw-alert-r1-0", "mcpgw-alert-r1-1", "mcpgw-alert-r1-1"]

    def bad_mark(**f):
        raise S.AlertJournalError("OSError")
    rids.clear()
    with pytest.raises(S.AlertJournalError):
        cli._alert_send("t", "b", "r2", state={}, mark=bad_mark, push=push_with("succeeded"))
    assert rids == []


def test_failed_alert_retries_in_process_without_restart(tmp_path):
    # Fails if: failed sends retry only at next startup -> while the gateway runs for long, alerts never go out even after a transient fault clears
    calls = []

    def flaky(t, b, rid, **k):
        calls.append(rid)
        if len(calls) == 1:
            raise RuntimeError("Feishu temporarily unreachable")
    pf = tmp_path / "alerts_pending.json"
    a = S.Alerter(flaky, pending_file=pf, retry_s=(0.05, 0.05))
    a.replay()
    a("k", "t", "x", "不用你做")
    import time
    for _ in range(200):
        if len(calls) >= 2 and not pf.exists():
            break
        time.sleep(0.01)
    assert len(calls) == 2 and calls[0] == calls[1] and not pf.exists()


def test_alerter_mark_raises_when_journal_cannot_be_written(tmp_path, monkeypatch):
    # Fails if: a channel switch that cannot be journaled is not reported -> the caller still pushes, restart resends the card on the old channel -> two
    seen = []
    a = S.Alerter(lambda t, b, rid, **k: seen.append(rid), pending_file=tmp_path / "p.json", background=False)
    a.replay()
    a("k", "t", "x", "不用你做")
    rid = seen[0]
    a._journal[rid] = {"t": "t", "b": "b", "tries": 0, "s": {}}

    def boom(*a_, **k):
        raise OSError("disk full")
    monkeypatch.setattr(S, "write_private", boom)
    with pytest.raises(S.AlertJournalError):
        a._mark(rid, via="push")
    assert a._journal[rid]["s"] == {}            # Write failed: memory does not count it as recorded either


def test_alert_fallback_category_is_one_message_and_reaches_bark_when_feishu_sends_nothing():
    # Fails if: the fallback push category sends both Feishu + Bark (also_bark) -> two per event; or does not fall back to Bark when Feishu sends nothing -> none arrive;
    #          the fallback category for "Feishu itself unusable" is not Bark-only (still touches Feishu; a bad token records unknown without falling back to Bark)
    from gideon import notifycat
    t = notifycat.load()
    cat = t.categories[KS.ALERT_FALLBACK_CATEGORY]
    assert cat.bark_fallback and not cat.also_bark and not cat.notify_sam and cat.feishu_to == "dm"
    b = t.categories[KS.ALERT_BARK_CATEGORY]
    assert b.channel == "bark" and not b.notify_sam      # Pinned to bark itself, independent of the global switch (the test pins the global one to bark)


def test_serve_takes_over_alert_journal_before_opening_the_port(monkeypatch):
    # Fails if: opening the port before taking over the journal -> alerts received while waiting for the lock live only in memory (lost if the process exits now); or a second instance opens without waiting for the lock.
    #          Replay first (exclusive lock), then bind
    from gideon.mcpgw import cli
    order = []
    alert = SimpleNamespace(replay=lambda: order.append("replay"), flush=lambda t: True)
    gw = SimpleNamespace(alert=alert, drain=lambda t: True)
    monkeypatch.setattr(cli, "build_gateway", lambda st=None, pw_file=None: (gw, {"server": {"bind": "127.0.0.1", "port": 1}}))
    monkeypatch.setattr(cli, "State", lambda: SimpleNamespace(killed=lambda: False, migrate_profiles=lambda: False))

    class Srv:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass
    monkeypatch.setattr(S, "make_http_server", lambda *a: order.append("bind") or Srv())
    with pytest.raises(KeyboardInterrupt):
        cli.main(["serve"])
    assert order == ["replay", "bind"]


def test_new_process_takes_over_alert_journal_only_after_old_one_exits(tmp_path):
    # Fails if: on restart the new process takes over the journal as soon as it binds the port while the old one is still draining and sending the same batch -> concurrent journal rewrites, lost or duplicate alerts.
    #          The new process must wait for the journal lock; alerts received meanwhile are kept in memory and merged to disk on takeover, then sent
    import time
    pf = tmp_path / "alerts_pending.json"
    old_sent, new_sent = [], []
    old = S.Alerter(lambda t, b, rid, **k: old_sent.append(t), pending_file=pf)
    old.replay()
    new = S.Alerter(lambda t, b, rid, **k: new_sent.append(t), pending_file=pf)
    th = threading.Thread(target=new.replay, daemon=True)
    th.start()
    new("k-new", "received by new process", "x", "不用你做")         # New process has not taken over: memory only, no send, no disk write
    assert not pf.exists()
    old("k-old", "received by old process during drain", "x", "不用你做")
    assert old.flush(5)
    time.sleep(0.2)
    assert th.is_alive() and new_sent == [] and old_sent == ["[MCP 入口] received by old process during drain"]
    assert not pf.exists()                                # Old process sent and left the journal; the new one has not written
    old.close()                                           # Old process exits
    th.join(5)
    assert not th.is_alive() and new.flush(5) and new_sent == ["[MCP 入口] received by new process"] and not pf.exists()
    new.close()


def test_push_retry_reuses_recorded_category(monkeypatch):
    # Fails if: retry / replay re-selects the category -> same request_id with different params (executor rejects "already used for another request") or Bark then Feishu sends two
    from gideon.mcpgw import cli
    got = []
    monkeypatch.setattr(KS, "alex_target", lambda: (_FS(), None))           # Feishu is usable again this time
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: got.append("card") or "om")
    cli._alert_send("t", "b", "r1", state={"via": "push", "cat": KS.ALERT_BARK_CATEGORY},
                    push=lambda t, b, c, rid=None, force=False: got.append((c, rid)) or "succeeded")
    assert got == [(KS.ALERT_BARK_CATEGORY, "mcpgw-alert-r1-0")]



def test_unreadable_alert_journal_is_kept_aside_not_overwritten(tmp_path, monkeypatch):
    # Fails if: an unreadable / corrupt journal at takeover is treated as empty, then overwritten or deleted on write -> pending alerts lost forever
    pf = tmp_path / "alerts_pending.json"
    pf.write_text('{"r1": {"t": "t", "b": "b", "tries": 0, "s": {}}')          # Truncated JSON
    a = S.Alerter(lambda t, b, rid, **k: None, pending_file=pf)
    assert a.replay() == 0
    bad = list(tmp_path.glob("alerts_pending.json.bad-*"))
    assert len(bad) == 1 and '"r1"' in bad[0].read_text()
    a.close()
    pf.write_text("{}")
    pf.chmod(0o000)                                                              # Unreadable, directory writable
    monkeypatch.setattr(S.os, "replace", lambda *x: (_ for _ in ()).throw(OSError("busy")))
    b = S.Alerter(lambda t, b, rid, **k: None, pending_file=pf)
    b.replay()
    b("k", "t", "x", "不用你做")
    assert b.flush(5) and pf.exists()                                             # Cannot move it aside: this process does not write it, the original file remains
    pf.chmod(0o600)
    b.close()


def _seq_prober(rounds):
    """Call i returns rounds[i] (the last round once exhausted); counts calls."""
    calls = []

    def prober(base, expect_closed=False, token=None):
        calls.append(expect_closed)
        return rounds[min(len(calls) - 1, len(rounds) - 1)]
    return prober, calls


def test_daily_conn_blip_once_retries_and_passes_silently(tmp_path):
    # Fails if: a single connection-level failure (status=0) is judged FAIL and pushed to Alex / no short wait before re-probing / the retry is not recorded in the result
    st, s, slept = State(tmp_path / "st"), Sent(), []
    ok = [("forged token -> 401", True, "status=401"), ("register localhost callback -> 400", True, "status=400")]
    blip = [("forged token -> 401", False, "status=0"), ("register localhost callback -> 400", True, "status=400")]
    prober, calls = _seq_prober([blip, ok])
    assert daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=slept.append) == 0
    assert s.pushes == [] and s.cards == [] and len(calls) == 2 and slept == [daily.RETRY_GAP_S] and slept[0] >= 1
    got = json.loads((st.root / "probe-daily.json").read_text())
    assert got["fails"] == [] and got["retried"] == ["forged token -> 401"]


def test_daily_conn_fail_persisting_is_capped_and_pushes(tmp_path):
    # Fails if: retries on persistent connection failure are unbounded (cron hangs) / still failing after retries but Alex is not alerted
    st, s, slept = State(tmp_path / "st"), Sent(), []
    bad = [("forged token -> 401", False, "status=0"), ("b", True, "")]
    prober, calls = _seq_prober([bad])
    assert daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=slept.append) == 0
    assert len(calls) == 1 + daily.RETRIES and len(slept) == daily.RETRIES
    (title, body), = s.pushes
    assert "forged token -> 401" in body and len(s.cards) == 1


def test_daily_wrong_status_is_not_retried(tmp_path):
    # Fails if: a wrong status code (e.g. 200) from the entry is re-probed too - delaying the alert, and a lucky later match could wash it out
    st, s, slept = State(tmp_path / "st"), Sent(), []
    bad = [("unauthorized /mcp -> 401", False, "status=200")]
    prober, calls = _seq_prober([bad, [("unauthorized /mcp -> 401", True, "status=401")]])
    daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=slept.append)
    assert len(calls) == 1 and slept == [] and len(s.pushes) == 1


def test_daily_retry_keeps_real_failures_and_sees_dependent_leaks(tmp_path):
    # Fails if: the retry round replaces the whole result (b, a real FAIL in round 1, washed out by a lucky PASS in round 2) / only the connection-failed item is replaced
    # (d "no tool list", derived from the same request, passes vacuously at status=0 in round 1; a leak actually seen in the retry round would be dropped)
    st, s = State(tmp_path / "st"), Sent()
    r1 = [("a", False, "status=0"), ("b", True, ""), ("c", True, ""), ("d", True, "")]
    r2 = [("a", True, "status=401"), ("b", False, "status=200"), ("c", True, ""), ("d", False, "leak")]
    r3 = [("a", True, ""), ("b", True, ""), ("c", True, ""), ("d", True, "")]
    prober, calls = _seq_prober([r1, r2, r3])
    daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=lambda _: None)
    assert json.loads((st.root / "probe-daily.json").read_text())["fails"] == ["b", "d"] and len(calls) == 2


def test_daily_item_first_flaking_in_last_round_still_gets_retried(tmp_path):
    # Fails if: retries are per round, not per item - an item first hitting status=0 in the last round gets no retry and is pushed to Alex as FAIL
    st, s = State(tmp_path / "st"), Sent()
    r1 = [("a", False, "status=0"), ("b", True, "")]
    r2 = [("a", False, "status=0"), ("b", True, "")]
    r3 = [("a", True, ""), ("b", False, "status=0")]
    r4 = [("a", True, ""), ("b", True, "")]
    prober, calls = _seq_prober([r1, r2, r3, r4])
    assert daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=lambda _: None) == 0
    assert s.pushes == [] and len(calls) == 4


def test_daily_alternating_flakes_are_bounded_by_max_rounds(tmp_path):
    # Fails if: no cap on total retry rounds when different items jitter in turn
    st, s = State(tmp_path / "st"), Sent()
    names = [f"i{k}" for k in range(20)]
    rounds = [[(n, n != names[i], "status=0" if n == names[i] else "") for n in names] for i in range(20)]
    prober, calls = _seq_prober(rounds)
    daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=lambda _: None)
    assert len(calls) == 1 + daily.MAX_ROUNDS and len(s.pushes) == 1


def test_daily_exhausted_item_is_not_washed_by_extra_rounds(tmp_path):
    # Fails if: a already used up RETRIES and still cannot connect, but a lucky pass in the extra round for b washes it into PASS (missed alert)
    st, s = State(tmp_path / "st"), Sent()
    r1 = [("a", False, "status=0"), ("b", True, "")]
    r2 = [("a", False, "status=0"), ("b", True, "")]
    r3 = [("a", False, "status=0"), ("b", False, "status=0")]
    r4 = [("a", True, ""), ("b", True, "")]
    prober, calls = _seq_prober([r1, r2, r3, r4])
    daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=lambda _: None)
    assert json.loads((st.root / "probe-daily.json").read_text())["fails"] == ["a"] and len(calls) == 4


def test_daily_real_failure_does_not_wait_for_other_items_retries(tmp_path):
    # Fails if: after a real failure (wrong status) is confirmed, still waiting several retry rounds for another item's jitter, delaying the security alert
    st, s, slept = State(tmp_path / "st"), Sent(), []
    r1 = [("a", False, "status=0"), ("b", False, "status=200")]
    prober, calls = _seq_prober([r1, [("a", True, ""), ("b", True, "")]])
    daily.run(cfg_live(), st, prober=prober, push=s.push, send=s.send, sleep=slept.append)
    assert len(calls) == 1 and slept == [] and len(s.pushes) == 1
    assert json.loads((st.root / "probe-daily.json").read_text())["fails"] == ["a", "b"]
