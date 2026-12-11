# -*- coding: utf-8 -*-
"""Public MCP own probe credential: the deliberately failing requests of probe / probe-daily must not be treated as a scan (no card) nor consume global registration quota;
the same requests without a credential (a stranger) are still counted and alerted. Executor / alerts / clock are faked; the probe checklist runs over a real http.server loopback."""
from __future__ import annotations

import json
import threading

import pytest

from gideon.mcpgw import cli, daily, probe
from gideon.mcpgw import server as S
from gideon.mcpgw.state import PROBE_TTL, State

from tests.test_mcpgw import RU, Clock, make, post_json


def rpc(gw, tok, method, headers=None):
    return post_json(gw, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": method}, {"authorization": f"Bearer {tok}", **(headers or {})})


@pytest.fixture
def live(tmp_path):
    """Real HTTP layer + production limits (unauth 20 / 5 min, register 5 / hour) -> (base, st, alerts, gw)."""
    gw, st, _, alerts, clock = make(tmp_path)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", st, alerts, gw
    srv.shutdown()
    srv.server_close()


def _audit(st):
    return [json.loads(x) for x in st.audit_path.read_text("utf-8").splitlines()]


def test_probe_with_credential_three_times_no_alert_and_register_quota_intact(live):
    # Fails if: a credentialed probe still counts toward scans (unauth-burst), still consumes global registration quota (register-limit), lacks a probe mark in the audit,
    #          or the checklist verdict changes with the credential (something that should be rejected is not)
    base, st, alerts, gw = live
    for _ in range(3):   # Real-world pattern: several manual probes back to back + the daily probe in the same hour
        with probe.credential(st) as tok:
            res = probe.run(base, token=tok)
        assert res and all(ok for _, ok, _ in res), [r for r in res if not r[1]]
    assert alerts == [], alerts
    rej = [e for e in _audit(st) if e["ev"] in ("unauthorized", "denied", "token_bad_client")]
    assert rej and all(e.get("probe") is True for e in rej), rej
    assert not [e for e in _audit(st) if e["ev"] == "register_limited"]
    for i in range(5):   # All 5 global slots intact: a real client re-adding the connector can still register
        r = post_json(gw, "/oauth/register", {"client_name": f"g{i}", "redirect_uris": [RU]})
        assert r.status == 201, (i, r.body)


def test_probe_without_credential_still_counts_and_alerts(live):
    # Fails if: the same requests without a credential (a stranger) are exempted too - the exemption must be bound to a server-issued credential, not source IP / request shape
    base, st, alerts, _ = live
    for _ in range(3):
        probe.run(base)
    keys = {k for k, *_ in alerts}
    assert "unauth-burst" in keys and "register-limit" in keys, keys
    assert not any("probe" in e for e in _audit(st))


def test_forged_expired_or_ended_credential_is_a_stranger(tmp_path):
    # Fails if: a made-up / expired / already-deleted credential is accepted (a stranger could bypass alerts by adding a header), or an invalid credential leaves no invalid trace in the audit
    clock = Clock()
    gw, st, _, alerts, _ = make(tmp_path, clock=clock, unauth_alert_per_5min=5, ip_per_min=1000)
    forged = "gp_" + "A" * 43
    used = st.issue_probe()
    st.end_probe(used)
    old = st.issue_probe()
    clock.t += PROBE_TTL + 1   # No write transaction after expiry (nobody cleans up in passing): rely only on checking the expiry at verification
    for tok in (forged, used, old):
        alerts.clear()
        for _ in range(6):
            rpc(gw, "bad" * 15, "ping", headers={"x-gideon-probe": tok})
        assert any(k == "unauth-burst" for k, *_ in alerts), tok[:5]
        gw.lim.hits.pop("unauth", None)
    assert all(e.get("probe") == "invalid" for e in _audit(st) if e["ev"] == "unauthorized")


def test_probe_registered_client_has_no_alert_and_is_deleted_after(tmp_path):
    # Fails if: a probe-registered client triggers a "new app wants access" card, is not deleted after the probe (clients readback changed), or a normal client is deleted by mistake
    gw, st, _, alerts, _ = make(tmp_path)
    keep = json.loads(post_json(gw, "/oauth/register", {"client_name": "Grok", "redirect_uris": [RU]}).body)["client_id"]
    alerts.clear()
    with probe.credential(st) as tok:
        r = post_json(gw, "/oauth/register", {"client_name": "probe", "redirect_uris": [RU]}, {"x-gideon-probe": tok})
        assert r.status == 201
        pc = json.loads(r.body)["client_id"]
        assert pc in State(st.root).d["clients"]
    assert alerts == []
    left = State(st.root).d
    assert pc not in left["clients"] and keep in left["clients"] and left["probes"] == {}


def test_killed_probe_process_leaves_no_orphan_client(tmp_path):
    # Fails if: when the probe process is killed (never reaching end_probe), its registered clients stay forever and consume max_clients slots
    clock = Clock()
    gw, st, _, _, _ = make(tmp_path, clock=clock)
    tok = st.issue_probe()
    pc = json.loads(post_json(gw, "/oauth/register", {"client_name": "probe", "redirect_uris": [RU]}, {"x-gideon-probe": tok}).body)["client_id"]
    clock.t += PROBE_TTL - 10
    nxt = st.issue_probe()            # Not yet expired when the next probe starts
    assert pc in State(st.root).d["clients"]
    clock.t += 20                     # The killed run's credential has expired
    st.end_probe(nxt)                 # Cleaned up when the next probe returns its credential
    assert pc not in State(st.root).d["clients"]


def test_credential_never_lands_in_audit_or_state_plaintext(live):
    # Fails if: the plaintext credential is written to the audit / state.json (the audit is shipped to the NAS via logship, so the secret would leave the server)
    base, st, _, _ = live
    with probe.credential(st) as tok:
        probe.run(base, token=tok)
        assert tok not in st.path.read_text("utf-8")
    assert tok not in st.audit_path.read_text("utf-8")


def test_probe_traffic_does_not_trip_ip_rate_alert(tmp_path):
    # Fails if: probes still count toward the per-source-IP rate limit (10.0.1.1 hairpin), so one probe round + retry triggers a "an address is requesting too often" card
    gw, st, _, alerts, _ = make(tmp_path, ip_per_min=5)
    with probe.credential(st) as tok:
        for _ in range(10):
            assert rpc(gw, "x" * 43, "ping", headers={"x-gideon-probe": tok}).status == 401
    assert alerts == []
    for _ in range(6):
        rpc(gw, "x" * 43, "ping")
    assert any(k == "rate-ip" for k, *_ in alerts)


def test_daily_holds_credential_for_all_rounds_and_still_judges(tmp_path):
    # Fails if: probe-daily sends no credential (cards every morning), the retry round lacks it, the credential is not deleted afterwards, or failures are swallowed with a credential (verdict must stay honest)
    st = State(tmp_path / "st")
    seen, pushed = [], []

    def prober(base, expect_closed=False, token=None):
        seen.append(token and st.probe_id(token))
        if len(seen) == 1:   # Round 1 has only connection-level jitter -> retry; the retry round has a real failure
            return [("a", False, "status=0"), ("b", True, "")]
        return [("a", True, ""), ("b", False, "status=200")]

    cfg = {"probe": {"public_live": True}, "server": {"public_base": "https://x"}}
    rc = daily.run(cfg, st, prober=prober, push=lambda t, b: pushed.append(b) or "succeeded", send=lambda *a: None, sleep=lambda _: None)
    assert rc == 0 and pushed and "b" in pushed[0]
    assert len(seen) == 2 and all(seen), seen
    assert State(st.root).d["probes"] == {}


def test_daily_ends_credential_even_if_probe_raises(tmp_path):
    # Fails if: the credential stays in state when the probe raises (could be abused for 30 minutes / accumulates)
    st = State(tmp_path / "st")
    cfg = {"probe": {"public_live": True}, "server": {"public_base": "https://x"}}
    with pytest.raises(ZeroDivisionError):
        daily.run(cfg, st, prober=lambda *a, **k: 1 / 0, push=lambda *a: "succeeded", send=lambda *a: None)
    assert State(st.root).d["probes"] == {}


def _own(monkeypatch, base):
    """Make the CLI accept base as our own entry (the LAN listener from production config replaced by the test loopback port)."""
    cfg = S.load_config()
    cfg["server"]["bind"], cfg["server"]["port"] = "127.0.0.1", int(base.rsplit(":", 1)[1])
    monkeypatch.setattr(S, "load_config", lambda *a: cfg)


def test_cli_probe_uses_credential_unless_as_stranger(live, monkeypatch):
    # Fails if: bin/gideon-mcp probe sends no credential by default (that once alarmed the owner), or --as-stranger also sends one
    base, st, alerts, _ = live
    _own(monkeypatch, base)
    for _ in range(3):
        assert cli.main(["--state-dir", str(st.root), "probe", base]) == 0
    assert alerts == []
    for _ in range(3):
        cli.main(["--state-dir", str(st.root), "probe", base, "--as-stranger"])
    assert {"unauth-burst", "register-limit"} <= {k for k, *_ in alerts}


def test_probe_session_ended_between_check_and_register_leaves_no_client(tmp_path):
    # Fails if: after the gateway validated the credential but before persisting, the probe process calls end_probe and the client is still created (orphan holding a max_clients slot until the next probe)
    gw, st, _, alerts, _ = make(tmp_path)
    tok = st.issue_probe()
    real = st.probe_id

    def check_then_end(t):
        sid = real(t)
        st.end_probe(tok)   # Simulate another process returning the credential right now
        return sid

    st.probe_id = check_then_end
    r = post_json(gw, "/oauth/register", {"client_name": "probe", "redirect_uris": [RU]}, {"x-gideon-probe": tok})
    assert r.status == 400
    assert State(st.root).d["clients"] == {} and alerts == []


def test_probe_rate_bucket_is_per_session(tmp_path):
    # Fails if: all probe sessions share one per-minute bucket, so a manual probe and the daily probe in the same minute make the latter get 429 and report a false FAIL
    gw, st, _, _, _ = make(tmp_path)
    with probe.credential(st) as t1:
        for _ in range(S.PROBE_PER_MIN):
            rpc(gw, "x" * 43, "ping", headers={"x-gideon-probe": t1})
        with probe.credential(st) as t2:
            assert rpc(gw, "x" * 43, "ping", headers={"x-gideon-probe": t2}).status == 401
        assert rpc(gw, "x" * 43, "ping", headers={"x-gideon-probe": t1}).status == 429


def test_probe_register_quota_is_per_session(tmp_path):
    # Fails if: all probe sessions share one registration quota, so after an hour of runs a normal probe gets 429 and the daily probe reports a false FAIL
    gw, st, _, _, _ = make(tmp_path)
    bad = {"client_name": "probe", "redirect_uris": ["https://localhost/x"]}
    for _ in range(S.PROBE_REGISTER_PER_HOUR + 1):
        with probe.credential(st) as tok:
            assert post_json(gw, "/oauth/register", bad, {"x-gideon-probe": tok}).status == 400


def test_probe_never_follows_redirects_with_credential(tmp_path):
    # Fails if: the probe follows 3xx (the credential header would be carried to the redirect host, letting a stranger bypass alerts)
    from http.server import BaseHTTPRequestHandler, HTTPServer
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            got.append((self.path, self.headers.get("X-Gideon-Probe")))
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        res = probe.run(f"http://127.0.0.1:{srv.server_address[1]}", token="gp_secret")
    finally:
        srv.shutdown()
        srv.server_close()
    assert got and not any(p == "/stolen" for p, _ in got), got
    assert not all(ok for _, ok, _ in res)   # 302 is not an expected rejection code; honestly judged FAIL


def test_cli_probe_never_sends_credential_to_foreign_base(tmp_path, monkeypatch):
    # Fails if: bin/gideon-mcp probe <any base> sends the local valid credential to a host that is not our own entry (it could then bypass alerts)
    from http.server import BaseHTTPRequestHandler, HTTPServer
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            got.append(self.headers.get("X-Gideon-Probe"))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cli.main(["--state-dir", str(tmp_path / "st"), "probe", f"http://127.0.0.1:{srv.server_address[1]}"])
    finally:
        srv.shutdown()
        srv.server_close()
    assert got and not any(got), got
