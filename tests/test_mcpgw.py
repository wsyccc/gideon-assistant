# -*- coding: utf-8 -*-
"""Unified public MCP entry point. Executor / notifications / clock are all faked; one test goes through a real loopback http.server.
Alert texts (Alerter.alert arguments / bodies) are owner-facing Lark cards and stay Chinese by design."""
from __future__ import annotations

import base64
import hashlib
import json
import stat
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from gideon import config as C
from gideon.mcpgw import probe
from gideon.mcpgw import server as S
from gideon.mcpgw import tools as T
from gideon.mcpgw.state import State, check_password, hash_password

PW = "correct horse battery"
RU = "https://grok.example.com/cb"
VER = "v" * 50


class Clock:
    t = 1_000_000.0

    def __call__(self):
        return self.t


class Cap:
    def __init__(self, id, enabled=True):
        self.id, self.enabled = id, enabled


class Reg:
    ENABLED = {"idle.floor_check", "idle.scrub_text", "ha.say_room"}

    def capability(self, cid):
        return Cap(cid, cid in self.ENABLED)


def make(tmp_path, clock=None, results=None, **limits):
    cfg = S.load_config()
    cfg["server"]["bind"] = "127.0.0.1"
    cfg["limits"].update(limits)
    clock = clock or Clock()
    st = State(tmp_path / "st", now=clock)
    pw = tmp_path / "pw"
    pw.write_text(hash_password(PW) + "\n")
    calls, alerts = [], []

    def execute(cap, params, profile, rid):
        calls.append((cap, params, profile, rid))
        return (results or {}).get(cap, {"status": "succeeded", "message": "", "result": {"satisfied": True, "floor": 99, "ok": True}})

    def alert(k, t, happened, todo, detail=""):
        text = S.Alerter.text(t, happened, todo, detail)
        # Red when: the alert body isn't the plain three parts / says things like "not a fault" or "no problem" (owner preference: don't mention faults when there are none)
        from gideon import plainout
        assert plainout.problem(text, family=True) is None, (plainout.problem(text, family=True), text)
        alerts.append((k, t, text))

    gw = S.Gateway(cfg, st, Reg(), execute, alert, now=clock, pw_file=pw)
    return gw, st, calls, alerts, clock


def req(method, path, body=b"", headers=None, peer="203.0.113.5"):
    return S.Req(method, path, {k.lower(): v for k, v in (headers or {}).items()}, body, peer)


def post_json(gw, path, obj, headers=None, **kw):
    return gw.handle(req("POST", path, json.dumps(obj).encode(), {"content-type": "application/json", **(headers or {})}, **kw))


def register(gw, uri=RU, name="Grok"):
    r = post_json(gw, "/oauth/register", {"client_name": name, "redirect_uris": [uri]})
    assert r.status == 201, r.body
    return json.loads(r.body)["client_id"]


def challenge(v=VER):
    return base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def authorize(gw, cid, profile="owner", pw=PW, decision="allow", ru=RU, peer="203.0.113.5"):
    from urllib.parse import urlencode, quote
    q = {"client_id": cid, "redirect_uri": ru, "code_challenge": challenge(), "code_challenge_method": "S256", "state": "st1", "response_type": "code"}
    g = gw.handle(req("GET", "/oauth/authorize?" + urlencode(q), peer=peer))
    assert g.status == 200, g.body
    csrf = gw._csrf(cid, ru, q["code_challenge"], "st1")
    body = urlencode({**q, "csrf": csrf, "profile": profile, "password": pw, "decision": decision})
    return gw.handle(req("POST", "/oauth/authorize", body.encode(), peer=peer))


def get_tokens(gw, profile="owner", cid=None):
    cid = cid or register(gw)
    r = authorize(gw, cid, profile)
    assert r.status == 302, r.body
    code = parse_qs(urlsplit(r.headers["Location"]).query)["code"][0]
    from urllib.parse import urlencode
    t = gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": RU, "code_verifier": VER}).encode()))
    assert t.status == 200, t.body
    return cid, json.loads(t.body)


def rpc(gw, tok, method, params=None, mid=1, **kw):
    return post_json(gw, "/mcp", {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, {"authorization": f"Bearer {tok}"}, **kw)


def body(r):
    return json.loads(r.body)


# ———— Auth ————
def test_full_oauth_flow_and_tools_list_is_profile_scoped(tmp_path):
    # Red when: after issuing a token the profile's allow-list isn't visible, or tools of other profiles / disabled capabilities are
    gw, *_ = make(tmp_path)
    _, tk = get_tokens(gw, "muse")
    names = [t["name"] for t in body(rpc(gw, tk["access_token"], "tools/list"))["result"]["tools"]]
    assert names == ["check_floor", "scrub_outbound"]   # ask_owner / record_sale capabilities are proposed → invisible
    _, tg = get_tokens(gw, "owner")
    assert [t["name"] for t in body(rpc(gw, tg["access_token"], "tools/list"))["result"]["tools"]] == ["announce"]


def test_unauthenticated_mcp_gets_401_without_tools_or_version(tmp_path):
    # Red when: unauthorized responses carry a tool list / Server version / no WWW-Authenticate
    gw, *_ = make(tmp_path)
    r = post_json(gw, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status == 401 and b"tools" not in r.body and b"inputSchema" not in r.body
    assert "resource_metadata" in r.headers["WWW-Authenticate"]
    r2 = rpc(gw, "A" * 43, "tools/list")
    assert r2.status == 401


def test_wrong_password_denied_and_locks_after_n_failures(tmp_path):
    # Red when: a code is issued despite a wrong passphrase; or repeated failures don't lock
    gw, st, _, alerts, _ = make(tmp_path, login_fail_per_10min=3)
    cid = register(gw)
    for _ in range(3):
        assert authorize(gw, cid, pw="x" * 14).status == 403
    assert authorize(gw, cid).status == 429          # the 4th attempt is locked even with the right passphrase
    assert any(k == "login-lock" for k, *_ in alerts)
    assert not st.d["codes"]


def test_pkce_wrong_verifier_and_code_single_use(tmp_path):
    # Red when: PKCE validation is bypassed / codes can be redeemed twice
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    code = parse_qs(urlsplit(authorize(gw, cid).headers["Location"]).query)["code"][0]
    f = lambda v: gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": RU, "code_verifier": v}).encode()))
    assert f("w" * 50).status == 400                 # a wrong verifier also burns the code
    assert f(VER).status == 400                      # the code is void


def test_refresh_rotation_and_replay_revokes_family(tmp_path):
    # Red when: an old refresh can be exchanged again; the new token survives a replay
    from urllib.parse import urlencode
    gw, st, _, alerts, _ = make(tmp_path)
    cid, tk = get_tokens(gw)
    ref = lambda t: gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "refresh_token", "refresh_token": t, "client_id": cid}).encode()))
    r1 = ref(tk["refresh_token"])
    assert r1.status == 200
    new = json.loads(r1.body)
    assert rpc(gw, new["access_token"], "ping").status == 200
    assert ref(tk["refresh_token"]).status == 400    # replay
    assert rpc(gw, new["access_token"], "ping").status == 401   # the whole family is revoked
    assert any(k.startswith("replay-") for k, *_ in alerts)


def test_token_expires(tmp_path):
    # Red when: an access token still works after expiry
    gw, _, _, _, clock = make(tmp_path)
    _, tk = get_tokens(gw)
    assert rpc(gw, tk["access_token"], "ping").status == 200
    clock.t += 3601
    assert rpc(gw, tk["access_token"], "ping").status == 401


def test_revoke_endpoint_and_cli_style_revoke(tmp_path):
    # Red when: a token still works after revocation
    gw, st, *_ = make(tmp_path)
    cid, tk = get_tokens(gw)
    gw.handle(req("POST", "/oauth/revoke", f"token={tk['access_token']}".encode()))
    assert rpc(gw, tk["access_token"], "ping").status == 401
    cid2, tk2 = get_tokens(gw, "muse", cid=register(gw, name="M"))
    st.revoke_client(cid2)
    assert rpc(gw, tk2["access_token"], "ping").status == 401


# ———— Registration / callbacks ————
@pytest.mark.parametrize("uri", ["http://x.example.com/cb", "https://localhost/cb", "https://127.0.0.1/cb", "https://169.254.169.254/x",
                                 "https://[::1]/x", "https://u:p@x.example.com/cb", "https://x.example.com/cb#f", "myapp://cb", "https://intranet/cb",
                                 "https://x.example.com/../cb", "javascript:alert(1)", "https://0x7f.0.0.1/cb", "https://2130706433/cb"])
def test_register_rejects_unsafe_redirects(tmp_path, uri):
    # Red when: SSRF / open redirect / plaintext callbacks are accepted
    gw, *_ = make(tmp_path)
    assert post_json(gw, "/oauth/register", {"redirect_uris": [uri]}).status == 400


def test_register_alerts_and_has_no_permission_until_authorized(tmp_path):
    # Red when: new client registration doesn't alert; or tools are callable right after registering
    gw, st, _, alerts, _ = make(tmp_path)
    cid = register(gw)
    assert any(k == f"newclient-{cid}" for k, *_ in alerts)
    assert rpc(gw, "anything", "tools/list").status == 401


def test_register_rate_limit_and_client_cap(tmp_path):
    gw, *_ = make(tmp_path, register_per_hour=2, max_clients=8)
    register(gw)
    register(gw)
    assert post_json(gw, "/oauth/register", {"redirect_uris": [RU]}).status == 429


def test_authorize_unregistered_redirect_never_redirects(tmp_path):
    # Red when: a redirect_uri not in the registration still gets a 302 (open redirect)
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    r = gw.handle(req("GET", "/oauth/authorize?" + urlencode({"client_id": cid, "redirect_uri": "https://evil.example.com/", "code_challenge": challenge(), "code_challenge_method": "S256"})))
    assert r.status == 400 and "Location" not in r.headers


def test_authorize_requires_valid_csrf(tmp_path):
    # Red when: a POST without csrf issues a code
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    q = {"client_id": cid, "redirect_uri": RU, "code_challenge": challenge(), "code_challenge_method": "S256", "state": "s", "profile": "owner", "password": PW, "decision": "allow", "csrf": "bad"}
    assert gw.handle(req("POST", "/oauth/authorize", urlencode(q).encode())).status == 403


def test_authorize_page_escapes_client_name(tmp_path):
    # Red when: the self-reported client name isn't escaped → XSS on the authorize page
    from urllib.parse import urlencode
    gw, st, *_ = make(tmp_path)
    cid = register(gw)
    with st._tx():   # the name is sanitized at registration; here we bypass that and write to disk directly to check the authorize page still escapes (defense in depth)
        st.d["clients"][cid]["name"] = "<script>alert(1)</script>"
    r = gw.handle(req("GET", "/oauth/authorize?" + urlencode({"client_id": cid, "redirect_uri": RU, "code_challenge": challenge(), "code_challenge_method": "S256"})))
    assert b"<script>" not in r.body and b"&lt;script&gt;" in r.body
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


def _csp_directives(h: str) -> dict:
    return {p.split()[0]: p.split()[1:] for p in (x.strip() for x in h.split(";")) if p}


def test_authorize_page_csp_allows_only_this_clients_callback_origin(tmp_path):
    # Red when: form-action is only 'self' (Chrome blocks the 302 back to the client callback after POST and Grok never gets the code);
    # or a wildcard / another client's origin is allowed; or other CSP directives are loosened
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    register(gw, uri="https://other.example.org/cb", name="Other")
    r = gw.handle(req("GET", "/oauth/authorize?" + urlencode({"client_id": cid, "redirect_uri": RU, "code_challenge": challenge(), "code_challenge_method": "S256"})))
    assert r.status == 200
    d = _csp_directives(r.headers["Content-Security-Policy"])
    assert d["form-action"] == ["'self'", "https://grok.example.com"]
    assert d["default-src"] == ["'none'"] and d["frame-ancestors"] == ["'none'"] and d["style-src"] == ["'unsafe-inline'"]
    assert set(d) == {"default-src", "style-src", "form-action", "frame-ancestors"}


def test_error_pages_keep_form_action_self_only(tmp_path):
    # Red when: the error page (unregistered callback) also adds the request's redirect_uri origin to form-action
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    r = gw.handle(req("GET", "/oauth/authorize?" + urlencode({"client_id": cid, "redirect_uri": "https://evil.example.com/", "code_challenge": challenge(), "code_challenge_method": "S256"})))
    assert r.status == 400
    assert _csp_directives(r.headers["Content-Security-Policy"])["form-action"] == ["'self'"]


@pytest.mark.parametrize("uri,want", [
    ("https://grok.example.com/cb?x=1", "https://grok.example.com"),
    ("https://Grok.Example.com:8443/cb", "https://grok.example.com:8443"),
    ("https://a;script-src*.example.com/cb", None),
    ("https://a'b.example.com/cb", None),
    ("https://a,b.example.com/cb", None),
    ("https://*.example.com/cb", None),
    ("https://x.example.com:99999/cb", None),
    ("http://grok.example.com/cb", None),
    ("https://xn--fsqu00a.example/cb", "https://xn--fsqu00a.example"),
    ("https://例子.example/cb", None),
    ("https://fa\u00df.de/cb", None),
    ("https://a_b.example.com/cb", None),
])
def test_csp_origin_rejects_anything_that_could_inject_csp(uri, want):
    # Red when: ; ' , * in the host are spliced into the CSP header verbatim (directive injection / wildcard); a bad port raises; non-https passes
    assert S.csp_origin(uri) == want


@pytest.mark.parametrize("uri", ["https://例子.example/cb", "https://fa\u00df.de/cb", "https://a_b.example.com/cb"])
def test_register_rejects_redirect_whose_origin_csp_cannot_allow(tmp_path, uri):
    # Red when: registration accepts a callback that can't form a CSP source (non-ASCII / underscore) → the authorize page's form-action blocks and Allow hangs forever
    gw, *_ = make(tmp_path)
    assert post_json(gw, "/oauth/register", {"redirect_uris": [uri]}).status == 400


# ———— Minimal exposure ————
@pytest.mark.parametrize("path", ["/", "/admin", "/mcp/../x", "/mcp/", "//mcp", "/oauth", "/oauth/../mcp", "/oauth/%2e%2e/x", "/mcp%00", "/mcp?x=/../", "/.env", "/oauth/token/x"])
def test_only_exact_paths_exist(tmp_path, path):
    # Red when: any path outside the exact allow-list (including traversal forms) gets a 2xx / is routed
    gw, *_ = make(tmp_path)
    r = gw.handle(req("GET", path))
    assert r.status in (404, 401, 405, 400), (path, r.status)
    if path != "/mcp?x=/../":
        assert r.status == 404


def test_oversize_body_413_and_origin_rejected(tmp_path):
    # Red when: oversized bodies / unknown Origins get processed
    gw, *_ = make(tmp_path)
    assert gw.handle(req("POST", "/mcp", b"x" * (gw.max_body + 1))).status == 413
    assert gw.handle(req("POST", "/mcp", b"{}", {"origin": "https://evil.example"})).status == 403


def test_ip_rate_limit_429_with_alert_and_xff_only_from_trusted_proxy(tmp_path):
    # Red when: rate limiting doesn't work; or untrusted sources can switch IPs via X-Forwarded-For
    gw, _, _, alerts, _ = make(tmp_path, ip_per_min=3)
    for i in range(3):
        assert gw.handle(req("GET", "/nope", headers={"x-forwarded-for": f"9.9.9.{i}"})).status == 404
    assert gw.handle(req("GET", "/nope", headers={"x-forwarded-for": "9.9.9.99"})).status == 429   # untrusted source; XFF ignored
    assert any(k == "rate-ip" for k, *_ in alerts)
    # trusted reverse proxy: distinguished by the last XFF entry
    assert gw.handle(req("GET", "/nope", headers={"x-forwarded-for": "8.8.8.8"}, peer="10.0.1.4")).status == 404


def test_token_rate_limit(tmp_path):
    # Red when: a single token can call without limit
    gw, _, _, alerts, _ = make(tmp_path, token_per_min=2, ip_per_min=1000)
    _, tk = get_tokens(gw)
    assert rpc(gw, tk["access_token"], "ping").status == 200
    assert rpc(gw, tk["access_token"], "ping").status == 200
    assert rpc(gw, tk["access_token"], "ping").status == 429
    assert any(k.startswith("rate-tok-") for k, *_ in alerts)


def test_unauth_burst_alert(tmp_path):
    # Red when: many 401s don't alert
    gw, _, _, alerts, _ = make(tmp_path, unauth_alert_per_5min=5, ip_per_min=1000)
    for _ in range(6):
        rpc(gw, "bad" * 15, "ping")
    assert any(k == "unauth-burst" for k, *_ in alerts)


# ———— Tool allow-list ————
def test_call_allowed_tool_goes_through_executor_with_principal_and_filters_result(tmp_path):
    # Red when: the executor isn't used / the result leaks the floor price
    gw, _, calls, *_ = make(tmp_path)
    _, tk = get_tokens(gw, "muse")
    r = rpc(gw, tk["access_token"], "tools/call", {"name": "check_floor", "arguments": {"item_id": "idle-abc", "offer_cad": 120}})
    res = body(r)["result"]
    assert res["isError"] is False and json.loads(res["content"][0]["text"]) == {"satisfied": True}   # floor:99 filtered out
    assert calls == [("idle.floor_check", {"item_id": "idle-abc", "offer_cad": 120}, "muse", None)]


def test_tool_outside_profile_is_refused_and_alerts(tmp_path):
    # Red when: Grok can call Muse's tools / disabled tools / nonexistent tools; no alert
    gw, _, calls, alerts, _ = make(tmp_path)
    _, tk = get_tokens(gw, "owner")
    for name in ("check_floor", "ac_set_temperature", "tesla_unlock", "../x", 5):
        r = rpc(gw, tk["access_token"], "tools/call", {"name": name, "arguments": {}})
        assert body(r)["error"]["code"] == -32602
    assert calls == [] and any(k.startswith("wl-") for k, *_ in alerts)


@pytest.mark.parametrize("args", [{"item_id": "a", "offer_cad": 1}, {"item_id": "idle-abc"}, {"item_id": "idle-abc", "offer_cad": "12"},
                                  {"item_id": "idle-abc", "offer_cad": True}, {"item_id": "idle-abc", "offer_cad": -1}, {"item_id": "idle-abc", "offer_cad": 1e12},
                                  {"item_id": "idle-abc", "offer_cad": 1, "extra": 1}, {"item_id": "../../etc/passwd", "offer_cad": 1}, {"item_id": "idle-abc\n", "offer_cad": 1},
                                  {"item_id": "idle-abc", "offer_cad": float("nan")}, "str"])
def test_bad_arguments_rejected_before_executor(tmp_path, args):
    # Red when: out-of-range / wrong type / extra keys / path-like ids reach the executor
    gw, _, calls, *_ = make(tmp_path)
    _, tk = get_tokens(gw, "muse")
    r = rpc(gw, tk["access_token"], "tools/call", {"name": "check_floor", "arguments": args})
    assert "error" in body(r) and calls == []


def test_validate_ranges_and_injection_text():
    # Red when: the AC temperature range isn't enforced / free text with control or bidi characters passes
    assert T.validate("ac_set_temperature", {"temp_c": 22})[0] == {"temp_c": 22}
    for bad in (17, 27, 22.5, "22", True):
        assert T.validate("ac_set_temperature", {"temp_c": bad})[0] is None
    assert T.validate("announce", {"text": "hi\x00"})[0] is None
    assert T.validate("announce", {"text": "a‮b"})[0] is None
    assert T.validate("announce", {"text": "x" * 121})[0] is None
    assert T.validate("announce", {"text": "ok", "room": "attic"})[0] is None
    assert T.validate("curtain", {"action": "open"})[0] == {"action": "open"}


def test_write_tool_request_id_is_stable_for_retry_and_distinct_for_new_call(tmp_path):
    # Red when: retries of the same JSON-RPC request get different request_ids (would execute twice); different requests get the same one
    Reg.ENABLED = Reg.ENABLED | {"ha.cover_set"}
    try:
        gw, _, calls, *_ = make(tmp_path)
        _, tk = get_tokens(gw, "owner")
        c = lambda mid, a: rpc(gw, tk["access_token"], "tools/call", {"name": "curtain", "arguments": {"action": a}}, mid=mid)
        gw.cfg["profile"]["owner"]["tools"].append("curtain")
        c(7, "open")
        c(7, "open")
        c(8, "open")
        assert calls[0][3] == calls[1][3] != calls[2][3] and calls[0][3].startswith("mcp-owner-")
        # retries inside the window reuse the rid; but the window counts from first sight and isn't renewed — the same command repeated within one authorization can't be swallowed as retries forever
        gw.now.t += S.RID_WINDOW / 2
        c(7, "open")
        assert calls[-1][3] == calls[0][3]
        gw.now.t += S.RID_WINDOW / 2 + 1
        c(7, "open")
        assert calls[-1][3] != calls[0][3]
        first_new = calls[-1][3]
        # days later a new session counts from the same id again → must be a new request_id (otherwise the executor returns the old receipt as a "fake success" and the blinds don't move)
        gw.now.t += S.RID_WINDOW + 1
        c(7, "open")
        assert calls[-1][3] not in (calls[0][3], calls[2][3], first_new)
        _, tk2 = get_tokens(gw, "owner")   # another authorization (new family) with the same id and params → also a new call
        rpc(gw, tk2["access_token"], "tools/call", {"name": "curtain", "arguments": {"action": "open"}}, mid=7)
        assert calls[-1][3] not in (calls[0][3], calls[-2][3])
    finally:
        Reg.ENABLED = {"idle.floor_check", "idle.scrub_text", "ha.say_room"}


def test_unknown_status_is_reported_as_do_not_retry(tmp_path):
    # Red when: unknown is described as success / failures leak internals
    gw, *_ = make(tmp_path, results={"idle.scrub_text": {"status": "unknown", "message": "psql password=hunter2 stack", "result": None}})
    _, tk = get_tokens(gw, "muse")
    r = rpc(gw, tk["access_token"], "tools/call", {"name": "scrub_outbound", "arguments": {"text": "hello"}})
    t = body(r)["result"]
    assert t["isError"] is True and "hunter2" not in t["content"][0]["text"] and "do not retry" in t["content"][0]["text"]


def test_config_forbids_dangerous_capabilities_and_wildcard_bind():
    # Red when: spending / vehicle-control / deletion / internal capabilities get allow-listed; bind 0.0.0.0 can start
    cfg = S.load_config()
    assert S.config_problems(cfg, C.load()) == []
    cfg["server"]["bind"] = "0.0.0.0"
    assert any("bind" in p for p in S.config_problems(cfg))
    cfg["server"]["bind"] = "10.0.1.6"
    T.TOOLS["evil"] = {"cap": "tesla.unlock", "write": True, "desc": "", "props": {}, "required": [], "expose": []}
    cfg["profile"]["owner"]["tools"].append("evil")
    try:
        assert any("tesla.unlock" in p for p in S.config_problems(cfg))
    finally:
        del T.TOOLS["evil"]


def test_real_config_profiles_only_reference_registered_capabilities():
    # Red when: an allow-listed tool points at an unregistered capability
    assert S.config_problems(S.load_config(), C.load()) == []


# ———— Kill switch / audit ————
def test_kill_switch_blocks_everything_then_resume(tmp_path):
    # Red when: after the kill switch any request (including OAuth and valid tokens) gets a non-403
    gw, st, *_ = make(tmp_path)
    _, tk = get_tokens(gw)
    st.set_kill(True)
    for r in (rpc(gw, tk["access_token"], "ping"), gw.handle(req("GET", "/nope")), gw.handle(req("POST", "/oauth/token", b"x")),
              gw.handle(req("GET", "/oauth/authorize"))):
        assert r.status == 403
    st.set_kill(False)
    assert rpc(gw, tk["access_token"], "ping").status == 200
    assert stat.S_IMODE((st.root / "state.json").stat().st_mode) == 0o600


def test_audit_records_calls_without_tokens_or_long_text(tmp_path):
    # Red when: tokens / long free text from parameters appear in the audit
    gw, st, *_ = make(tmp_path)
    _, tk = get_tokens(gw, "muse")
    secret_text = "please call 604-555-1234 about SECRETWORDS"
    rpc(gw, tk["access_token"], "tools/call", {"name": "scrub_outbound", "arguments": {"text": secret_text}})
    rpc(gw, "x" * 40, "ping")
    log = st.audit_path.read_text("utf-8")
    assert "tool_call" in log and "unauthorized" in log and "SECRETWORDS" not in log and tk["access_token"] not in log and tk["refresh_token"] not in log
    assert stat.S_IMODE(st.audit_path.stat().st_mode) == 0o600


def test_state_stores_only_token_hashes(tmp_path):
    # Red when: the state file contains plaintext tokens
    gw, st, *_ = make(tmp_path)
    _, tk = get_tokens(gw)
    raw = (st.root / "state.json").read_text("utf-8")
    assert tk["access_token"] not in raw and tk["refresh_token"] not in raw


def test_password_hash_roundtrip():
    # Red when: a wrong passphrase passes / plaintext passphrase stored on disk
    h = hash_password("pw-1234567890")
    assert check_password("pw-1234567890", h) and not check_password("pw-1234567891", h) and "pw-123" not in h
    assert not check_password("x", "garbage")


def test_alerter_cooldown_and_never_raises():
    # Red when: alerts of the same kind flood; push failures take down the gateway
    clock = Clock()
    sent = []
    a = S.Alerter(lambda t, b, rid, **k: sent.append(t), now=clock)
    a("k", "t", "b", "不用你做")
    a("k", "t", "b", "不用你做")
    clock.t += 601
    a("k", "t", "b", "不用你做")
    assert a.flush() and len(sent) == 2
    bad = S.Alerter(lambda t, b, rid, **k: 1 / 0, now=clock)
    bad("z", "t", "b", "不用你做")
    bad("y", "t", "b", "不用你做")
    assert bad.flush()


def test_alerter_queue_full_does_not_start_cooldown():
    # Red when: dropping an alert because the queue is full still records a cooldown → after the queue recovers, the same kind of security event can't get in for 10 minutes
    clock, sent = Clock(), []
    a = S.Alerter(lambda t, b, rid, **k: sent.append(t), now=clock)
    a._worker = threading.Thread(target=lambda: None)        # pretend the worker is alive but not consuming: fill the queue first
    a._worker.is_alive = lambda: True
    for i in range(S.Alerter.QUEUE_MAX):
        a(f"fill-{i}", "t", "b", "不用你做")
    a("replay-x", "t", "b", "不用你做")                       # full: dropped
    assert "replay-x" not in a.last
    a._worker = None
    while not a._q.empty():
        a._q.get_nowait()
        a._q.task_done()
    a("replay-x", "t", "b", "不用你做")                       # queue empty: the same kind gets in immediately
    assert a.flush() and len(sent) == 1


def test_register_returns_fast_while_alert_send_blocks_and_alert_lands_once(tmp_path):
    # Red if: Alerter sends synchronously on the request thread (push + plain-language rewrite once made /oauth/register take 37–44 s to return 201,
    #         and Grok's add-connector dialog timed out) → registration waits for the sender's full 30 s; or background sends are lost / duplicated
    # Criterion: "sender still stuck and unsent when 201 returns" + a relative bound (far below the sender block time), ⛔ not an absolute 1s (flaky under a loaded pre-push)
    import time
    release, sent = threading.Event(), []
    BLOCK_S = 30.0

    def slow_send(title, body, rid, **k):
        release.wait(BLOCK_S)       # stand-in: the sender hangs for 30 s (model rewrite / slow Feishu)
        sent.append((title, body))

    gw, *_ = make(tmp_path)
    gw.alert = S.Alerter(slow_send, now=gw.now)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        import urllib.request
        t0 = time.monotonic()
        rq = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/oauth/register", method="POST",
                                    data=json.dumps({"client_name": "Grok", "redirect_uris": [RU]}).encode(),
                                    headers={"content-type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(rq, timeout=40) as r:
            assert r.status == 201
        assert time.monotonic() - t0 < BLOCK_S / 3
        assert sent == [] and not release.is_set()      # the sender is still stuck when 201 is returned: the request thread did not wait for it
        release.set()
        assert gw.alert.flush(5)
        assert len(sent) == 1 and "Grok" in sent[0][0] and "申请接入" in sent[0][1]
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()


def test_alert_texts_name_who_and_whether_to_act(tmp_path):
    # Red when: the new-client alert doesn't say who it is / whether the owner must act; underscores and dots from the self-reported name reach the conclusion (the plain-language gate would force a model rewrite)
    gw, st, _, alerts, _ = make(tmp_path)
    cid = register(gw, name="Grok_web.app")
    k, title, text = next(a for a in alerts if a[0] == f"newclient-{cid}")
    assert "Grok web app" in title and "要你做什么:是你刚在 Grok / Muse 里添加连接器就照常授权" in text
    assert f"revoke --client {cid}" in text.splitlines()[-1]


# ———— Real http shell + external probe checklist ————
@pytest.fixture
def live(tmp_path):
    gw, st, *_ = make(tmp_path)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", st
    srv.shutdown()
    srv.server_close()


def test_probe_checklist_all_pass_against_live_server_and_kill_reads_back_403(live):
    # Red when: any external probe check fails (unauthorized / traversal / oversized / SSRF callback / forged token / unknown Origin), or the readback after the kill switch isn't 403
    base, st = live
    res = probe.run(base)
    assert res and all(ok for _, ok, _ in res), [r for r in res if not r[1]]
    st.set_kill(True)
    closed = probe.run(base, expect_closed=True)
    assert closed and all(ok for _, ok, _ in closed), closed


def test_http_shell_does_not_leak_server_banner(live):
    # Red when: response headers leak the Python / http.server version
    import urllib.request
    base, _ = live
    try:
        urllib.request.urlopen(base + "/mcp")
    except Exception as e:
        hdr = str(e.headers).lower()
        assert "python" not in hdr and "basehttp" not in hdr


def test_public_mcp_service_is_resident_pm2_on_server():
    # Red when: public-mcp reverts to kind=manual / an ad-hoc systemd-run (the entry disappears on reboot), isn't on server, isn't watched by service-health,
    #         or the ecosystem template doesn't match the registry (pm2 name ≠ service id → deploy always reports "not in pm2"; no args serve / interpreter
    #         not none → it starts bin/gideon-mcp's usage text or runs as a node script; path isn't the main repo's bin/gideon-mcp → pm2_status reports wrong code)
    #          (bl-f9cfd646)
    from pathlib import Path
    from gideon.dev import deploy as D
    root = Path(__file__).resolve().parents[1]
    sv = next(s for s in D.load_services(root) if s.id == "public-mcp")
    assert sv.kind == "pm2" and sv.host == "server" and sv.success == "pm2_online"
    assert sv.script == "bin/gideon-mcp" and sv.ecosystem == "~/services/public_mcp/ecosystem.config.cjs"
    assert {"src/gideon", "config", "bin/gideon-mcp"} <= set(D.service_deps(sv))
    eco = (root / "services" / "public_mcp" / "ecosystem.config.cjs").read_text()
    assert 'name: "public-mcp"' in eco and 'args: "serve"' in eco and 'interpreter: "none"' in eco
    assert 'script: GIDEON + "/bin/gideon-mcp"' in eco and '"/Personal/Gideon"' in eco


def test_probe_daily_is_live_after_launch():
    # Red when: the entry is live (NPM proxy host enabled) but [probe] public_live is set back to false → the daily public probe silently skips,
    #         and nobody notices if the entry gets broken (allow-list gap / kill switch ineffective)
    import tomllib
    from pathlib import Path
    cfg = tomllib.loads((Path(__file__).resolve().parents[1] / "config" / "mcp_gateway.toml").read_text())
    assert cfg["probe"]["public_live"] is True


# ———— Regression locks for fixes from the pre-launch security review ————
def test_cli_revoke_in_other_process_reaches_running_server_and_is_not_resurrected(tmp_path):
    # Red when: State reads the disk only at startup → after a CLI (another process / another State instance) revokes, the running service still accepts old tokens,
    #         and its next write puts the revoked records back
    gw, st, *_ = make(tmp_path)
    _, tk = get_tokens(gw)
    assert rpc(gw, tk["access_token"], "ping").status == 200
    cli = State(st.root)                      # simulates bin/gideon-mcp revoke --all
    assert cli.revoke_client(None) > 0
    register(gw, name="later")                # the service writes right after (with no read in between) → must not write revoked records back
    assert rpc(gw, tk["access_token"], "ping").status == 401
    again = State(st.root)
    assert not again.d["tokens"] and list(again.d["clients"].values())[0]["name"] == "later"
    _, tk2 = get_tokens(gw, "muse", cid=register(gw, name="M"))
    State(st.root).revoke_client(None)        # after revocation the service doesn't write but gets a request → the read path must see it too
    assert rpc(gw, tk2["access_token"], "ping").status == 401


def test_login_lockout_cannot_be_raced_by_parallel_posts(tmp_path, monkeypatch):
    # Red when: the count is checked first and incremented only after scrypt → concurrent POSTs all squeeze into passphrase checking before the count rises
    import time as _t
    gw, *_ = make(tmp_path, login_fail_per_10min=3, ip_per_min=1000)
    cid = register(gw)
    tried = []

    def slow_check(pw, stored):
        tried.append(pw)
        _t.sleep(0.15)
        return False
    monkeypatch.setattr(S, "check_password", slow_check)
    out = []
    ths = [threading.Thread(target=lambda: out.append(authorize(gw, cid, pw="y" * 14).status)) for _ in range(10)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert len(tried) <= 3 and out.count(429) >= 7, (len(tried), out)


def test_correct_password_does_not_consume_lockout_budget(tmp_path):
    # Red when: the reserved failure slot isn't returned when the passphrase is right → the owner locks himself out after a few authorizations
    gw, *_ = make(tmp_path, login_fail_per_10min=2)
    for _ in range(4):
        assert authorize(gw, register(gw, name="ok")).status == 302


def test_authorize_form_post_with_own_origin_is_allowed(tmp_path):
    # Red when: with empty allowed_origins the browser's own Origin also gets 403 → authorize-page submits always fail and OAuth can't complete
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw)
    q = {"client_id": cid, "redirect_uri": RU, "code_challenge": challenge(), "code_challenge_method": "S256", "state": "st1"}
    body = urlencode({**q, "csrf": gw._csrf(cid, RU, q["code_challenge"], "st1"), "profile": "owner", "password": PW, "decision": "allow"}).encode()
    own = gw.handle(req("POST", "/oauth/authorize", body, {"origin": "https://gideon.home.example"}))
    assert own.status == 302 and "code=" in own.headers["Location"]
    evil = gw.handle(req("POST", "/oauth/authorize", body, {"origin": "https://evil.example"}))
    assert evil.status == 403


def test_invalid_authorize_request_is_not_an_open_redirect(tmp_path):
    # Red when: a wrong response_type / PKCE gets a 302 to the registered callback → anyone registering a callback could use this domain as a phishing springboard
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid = register(gw, uri="https://evil.example.com/x")
    r = gw.handle(req("GET", "/oauth/authorize?" + urlencode({"client_id": cid, "redirect_uri": "https://evil.example.com/x", "response_type": "token"})))
    assert r.status == 400 and "Location" not in r.headers


def test_rate_limiter_never_wipes_lockout_counters_and_ipv6_is_bucketed_by_64(tmp_path, monkeypatch):
    # Red when: exceeding the key cap clears everything (lockout / global counts reset = brute-force bypass); IPv6 counted per /128 (an attacker can rotate within a /64)
    from gideon.mcpgw.state import RateLimiter
    monkeypatch.setattr(RateLimiter, "MAX_KEYS", 50)
    lim = RateLimiter(Clock())
    for _ in range(3):
        lim.allow("loginfail:*", 100, 600)
    for i in range(200):
        lim.allow(f"ip:10.0.{i // 250}.{i % 250}", 60)
    assert lim.count("loginfail:*", 600) == 3 and len(lim.hits) <= 51
    assert S.Gateway.bucket("2001:db8:1:2::1") == S.Gateway.bucket("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert S.Gateway.bucket("2001:db8:1:3::1") != S.Gateway.bucket("2001:db8:1:2::1")
    assert S.Gateway.bucket("::ffff:203.0.113.5") == "203.0.113.5" == S.Gateway.bucket("203.0.113.5")
    gw, *_ = make(tmp_path, ip_per_min=2)
    xff = lambda a: gw.handle(req("GET", "/nope", headers={"x-forwarded-for": a}, peer="10.0.1.4")).status
    assert [xff(f"2001:db8:9:9::{i}") for i in range(1, 4)] == [404, 404, 429]


def test_refresh_with_wrong_client_does_not_burn_token(tmp_path):
    # Red when: another client_id brings a refresh → consumes a legitimate client's refresh (or obtains a token)
    from urllib.parse import urlencode
    gw, *_ = make(tmp_path)
    cid, tk = get_tokens(gw)
    other = register(gw, name="other")
    ref = lambda c: gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "refresh_token", "refresh_token": tk["refresh_token"], "client_id": c}).encode()))
    assert ref(other).status == 400
    assert ref(cid).status == 200


def test_idle_unauthorized_clients_are_reaped_so_registration_cannot_be_jammed(tmp_path):
    # Red when: anonymously registered clients are never cleaned up → max_clients fills within hours and the real Grok / Muse can't register
    clock = Clock()
    gw, st, *_ = make(tmp_path, clock=clock, max_clients=2, register_per_hour=100)
    keep, _ = get_tokens(gw)
    register(gw, name="junk")
    assert post_json(gw, "/oauth/register", {"client_name": "x", "redirect_uris": [RU]}).status == 400
    clock.t += S.IDLE_CLIENT_TTL + 1
    assert post_json(gw, "/oauth/register", {"client_name": "x", "redirect_uris": [RU]}).status == 201
    assert keep in State(st.root).d["clients"]


def test_client_name_is_sanitized_and_alerts_name_the_real_cli(tmp_path):
    # Red when: terminal escape sequences in the self-reported name reach alerts / `gideon-mcp clients` verbatim; alerts tell the owner to copy a nonexistent command
    gw, st, _, alerts, _ = make(tmp_path)
    cid = register(gw, name="\x1b]52;c;AAAA\x07Claude <b>")
    assert "\x1b" not in st.client(cid)["name"] and "<" not in st.client(cid)["name"]
    text = " ".join(b for _, _, b in alerts)
    assert "bin/gideon-mcp revoke" in text and "gideon-dev mcp" not in text


def _raw(base, data: bytes) -> bytes:
    import socket
    host, port = base.rsplit("/", 1)[-1].split(":")
    s = socket.create_connection((host, int(port)), timeout=3)
    s.sendall(data)
    buf = b""
    try:
        while True:
            b = s.recv(65536)
            if not b:
                break
            buf += b
    except OSError:
        pass
    s.close()
    return buf


def test_http_shell_head_has_no_body_and_chunked_request_closes_connection(live):
    # Red when: HEAD returns a body (the reverse proxy treats extra bytes as the next response); the connection isn't closed after 411 (an unread chunked body becomes the next request = smuggling)
    base, _ = live
    out = _raw(base, b"HEAD /nope HTTP/1.1\r\nHost: x\r\n\r\nGET /nope2 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    assert out.count(b"HTTP/1.1 404") == 2 and out.count(b'{"error"') == 1, out
    smug = b"GET /nope HTTP/1.1\r\nHost: x\r\n\r\n"
    out = _raw(base, b"POST /oauth/register HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n" + hex(len(smug))[2:].encode() + b"\r\n" + smug + b"\r\n0\r\n\r\n")
    assert out.count(b"HTTP/1.1 ") == 1 and b"411" in out, out


def test_code_redeem_after_client_revoked_issues_nothing(tmp_path, monkeypatch):
    # Red when: burning the code and issuing are two steps → a client revoked in between still gets a tool-capable token
    from urllib.parse import urlencode
    gw, st, *_ = make(tmp_path)
    cid = register(gw)
    code = parse_qs(urlsplit(authorize(gw, cid).headers["Location"]).query)["code"][0]
    import time as _t
    real_pkce = S.pkce_ok
    th = []

    def pkce_then_revoke(v, ch):      # while validation is in progress, "another process" (another State + thread) revokes this client
        t = threading.Thread(target=lambda: State(st.root).revoke_client(cid))
        t.start()
        th.append(t)
        _t.sleep(0.3)                 # old implementation: the burn transaction has ended, revocation slips in here, and issuance proceeds anyway
        return real_pkce(v, ch)
    monkeypatch.setattr(S, "pkce_ok", pkce_then_revoke)
    gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": RU, "code_verifier": VER}).encode()))
    th[0].join(5)
    assert not State(st.root).d["tokens"]    # new implementation: revocation waits for the transaction to end, and the issued token is deleted right after


def test_login_undo_removes_only_own_reservation():
    # Red when: undo deletes "the latest slot" → under concurrency an earlier successful request deletes a later failure record, erasing a failure
    from gideon.mcpgw.state import RateLimiter
    clock = Clock()
    lim = RateLimiter(clock)
    mine = lim.reserve("k", 5, 600)
    clock.t += 1
    lim.reserve("k", 5, 600)          # someone else's failure
    lim.undo("k", mine)
    assert lim.hits["k"] == [clock.t]


def test_rate_limiter_drops_stale_keys_of_any_prefix_but_keeps_live_lockouts(monkeypatch):
    # Red when: only ip: keys are evicted → expired loginfail / tok keys accumulate forever; or cleanup also clears lockouts still inside their window
    from gideon.mcpgw.state import RateLimiter
    monkeypatch.setattr(RateLimiter, "MAX_KEYS", 50)
    clock = Clock()
    lim = RateLimiter(clock)
    for i in range(40):
        lim.allow(f"tok:{i}", 30)
    clock.t += RateLimiter.MAX_WINDOW + 1
    lim.allow("loginfail:live", 5, 600)
    for i in range(20):
        lim.allow(f"loginfail:x{i}", 5, 600)
    assert not any(k.startswith("tok:") for k in lim.hits) and lim.count("loginfail:live", 600) == 1


def test_http_shell_caps_connections_at_accept_time(tmp_path, monkeypatch):
    # Red when: the slot is taken only after reading headers → many connect-but-never-send connections each hold a thread, unbounded
    import socket
    import time as _t
    monkeypatch.setattr(S, "MAX_CONCURRENT", 2)
    gw, *_ = make(tmp_path)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        idle = [socket.create_connection(("127.0.0.1", port), timeout=3) for _ in range(2)]   # connect only, never send
        _t.sleep(0.3)
        third = socket.create_connection(("127.0.0.1", port), timeout=3)
        third.sendall(b"GET /nope HTTP/1.1\r\nHost: x\r\n\r\n")
        try:
            assert third.recv(100) == b""                 # slots full: closed immediately, never processed (macOS sends RST → ConnectionResetError)
        except ConnectionResetError:
            pass
        for c in idle:
            c.close()
        _t.sleep(0.3)
        assert _raw(f"http://127.0.0.1:{port}", b"GET /nope HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n").startswith(b"HTTP/1.1 404")
    finally:
        srv.shutdown()
        srv.server_close()


# ———— Long-lived Bearer keys (muse profile only) ————
class _Tty:
    """Fake /dev/tty: records what is written (the plaintext key should appear only here)."""
    def __init__(self):
        self.buf = []

    def write(self, s):
        self.buf.append(s)

    def flush(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def key(self):
        import re
        return re.search(r"gk_[A-Za-z0-9_-]{40,}", "".join(self.buf)).group(0)


def _issue(tmp_path, st, profile="muse", pw=PW, tty=True):
    from gideon.mcpgw import cli
    t, asked = _Tty(), []
    rc = cli.issue_key(st, S.load_config(), profile, "", pw_file=tmp_path / "pw",
                       ask=lambda: asked.append(1) or pw, open_tty=(lambda: t) if tty else (lambda: None))
    return rc, t, asked


def test_issue_key_refuses_owner_profile(tmp_path):
    # Red if: owner is added to KEY_PROFILES / profiles aren't checked → the owner profile (reads home data, controls devices) gets a non-expiring key
    gw, st, *_ = make(tmp_path)
    for prof in ("owner", "grok", "nope", ""):
        rc, t, asked = _issue(tmp_path, st, prof)
        assert rc == 2 and not t.buf and not asked
    again = State(st.root)
    assert not again.d["keys"] and not again.d["clients"]
    assert [json.loads(x)["why"] for x in st.audit_path.read_text().splitlines()] == ["profile"] * 4


def test_issue_key_needs_password_and_terminal(tmp_path):
    # Red when: the passphrase isn't checked / keys are issued without a terminal (the plaintext could only go to stdout and into logs)
    gw, st, *_ = make(tmp_path)
    rc, t, _ = _issue(tmp_path, st, pw="wrong password!!")
    assert rc == 1 and not t.buf
    rc, t, asked = _issue(tmp_path, st, tty=False)
    assert rc == 2 and not asked
    assert not State(st.root).d["keys"]


def test_key_stored_as_hash_only_plaintext_never_on_disk_or_stdout(tmp_path, capsys):
    # Red when: the plaintext reaches state.json / audit / stdout, or the stored value isn't sha256
    from gideon.mcpgw.state import sha
    gw, st, *_ = make(tmp_path)
    rc, t, _ = _issue(tmp_path, st)
    assert rc == 0
    key = t.key()
    out = capsys.readouterr()
    assert key not in out.out + out.err and "issued" in out.out and "key active" in out.out
    d = State(st.root).d
    assert list(d["keys"]) == [sha(key)]
    for f in st.root.iterdir():
        assert key.encode() not in f.read_bytes(), f
    evs = [json.loads(x)["ev"] for x in st.audit_path.read_text().splitlines()]
    assert evs == ["key_issued"]
    assert stat.S_IMODE(st.path.stat().st_mode) == 0o600


class _MuseReg(Reg):
    ENABLED = Reg.ENABLED | {"muse.owner_confirm", "idle.record_sale"}


def test_key_sees_only_muse_tools_and_every_use_is_audited(tmp_path):
    # Red when: /mcp doesn't accept the key, the profile isn't muse, or use leaves no trace
    gw, st, *_ = make(tmp_path)
    gw.reg = _MuseReg()
    rc, t, _ = _issue(tmp_path, st)
    key = t.key()
    names = [x["name"] for x in body(rpc(gw, key, "tools/list"))["result"]["tools"]]
    assert names == ["check_floor", "scrub_outbound", "ask_owner", "record_sale"]
    assert rpc(gw, key, "ping").status == 200
    evs = [json.loads(x) for x in st.audit_path.read_text().splitlines()]
    used = [e for e in evs if e["ev"] == "key_used"]
    assert len(used) == 2 and all(e["profile"] == "muse" for e in used)
    assert key not in st.audit_path.read_text()
    # a key can't be used as a refresh token to get new tokens
    from urllib.parse import urlencode
    cid = used[0]["client"]
    r = gw.handle(req("POST", "/oauth/token", urlencode({"grant_type": "refresh_token", "refresh_token": key, "client_id": cid}).encode()))
    assert r.status != 200 and rpc(gw, key, "ping").status == 200


def test_key_revoke_client_and_all_take_effect_immediately(tmp_path):
    # Red when: revoke_client / revoke --all don't delete keys, or the running service still accepts keys revoked by another process
    from gideon.mcpgw import cli
    gw, st, *_ = make(tmp_path)
    _, t1, _ = _issue(tmp_path, st)
    _, t2, _ = _issue(tmp_path, st)
    k1, k2 = t1.key(), t2.key()
    assert rpc(gw, k1, "ping").status == 200 and rpc(gw, k2, "ping").status == 200
    cid1 = State(st.root).lookup(k1, "access")["client"]
    assert cli.main(["--state-dir", str(st.root), "revoke", "--client", cid1]) == 0   # another process (CLI) revokes
    assert rpc(gw, k1, "ping").status == 401 and rpc(gw, k2, "ping").status == 200
    assert cli.main(["--state-dir", str(st.root), "revoke", "--all"]) == 0
    assert rpc(gw, k2, "ping").status == 401
    assert not State(st.root).d["keys"]
    assert [json.loads(x)["ev"] for x in st.audit_path.read_text().splitlines()].count("revoked") == 2


def test_key_client_survives_idle_gc_and_oauth_revoke_kills_key(tmp_path):
    # Red when: idle-client cleanup deletes key clients without tokens (orphaning the key); /oauth/revoke doesn't recognize keys
    gw, st, _, _, clock = make(tmp_path)
    _, t, _ = _issue(tmp_path, st)
    key = t.key()
    clock.t += 10 * 86400
    assert st.gc_idle_clients(60) == 0 and rpc(gw, key, "ping").status == 200
    gw.handle(req("POST", "/oauth/revoke", f"token={key}".encode()))
    assert rpc(gw, key, "ping").status == 401 and not State(st.root).d["clients"]


def test_pw_file_override_requires_temp_state_dir(tmp_path, monkeypatch):
    # Red when: --pw-file can be used alone → issuing long-lived keys into production state with a self-made passphrase hash (bypassing the gateway passphrase)
    from gideon.mcpgw import cli
    called = []
    monkeypatch.setattr(cli, "issue_key", lambda *a, **k: called.append(1) or 0)
    monkeypatch.setattr(cli, "State", lambda *a, **k: called.append("state"))
    assert cli.main(["--pw-file", str(tmp_path / "mine"), "issue-key", "--profile", "muse"]) == 2
    prod = tmp_path / "prod"
    prod.mkdir()
    (tmp_path / "alias").symlink_to(prod)
    monkeypatch.setattr(cli, "STATE_DIR", prod)
    for sd in (prod, tmp_path / "alias", tmp_path / "x" / ".." / "prod"):   # explicitly pointing back at the production dir (incl. symlinks / ..) is refused too
        assert cli.main(["--state-dir", str(sd), "--pw-file", str(tmp_path / "mine"), "issue-key", "--profile", "muse"]) == 2
    assert not called


def test_serve_uses_pw_file_override(tmp_path, monkeypatch):
    # Red when: serve doesn't pass --pw-file to the gateway → in temp-state live tests the authorize page still reads the production passphrase
    from gideon.mcpgw import cli
    got = {}

    def fake_build(st=None, pw_file=None):
        got["pw"] = pw_file
        raise SystemExit(0)
    monkeypatch.setattr(cli, "build_gateway", fake_build)
    with pytest.raises(SystemExit):
        cli.main(["--state-dir", str(tmp_path / "st"), "--pw-file", str(tmp_path / "pw"), "serve"])
    assert got["pw"] == tmp_path / "pw"


def test_issue_key_rolls_back_when_terminal_write_fails(tmp_path):
    # Red when: the key is persisted first and not revoked after writing to the terminal fails → leaves an active long-lived key whose plaintext nobody received
    from gideon.mcpgw import cli
    gw, st, *_ = make(tmp_path)

    class Broken(_Tty):
        def write(self, s):
            raise OSError("tty gone")
    with pytest.raises(OSError):
        cli.issue_key(st, S.load_config(), "muse", "", pw_file=tmp_path / "pw", ask=lambda: PW, open_tty=lambda: Broken())
    d = State(st.root).d
    assert not d["keys"] and not d["clients"]


def test_passwd_with_temp_state_dir_never_touches_production_password(tmp_path, monkeypatch):
    # Red when: with a temp --state-dir and no --pw-file, passwd still writes the default (production) passphrase file
    from gideon.mcpgw import cli
    prod_pw = tmp_path / "prod.pw"
    prod_pw.write_text("PROD\n")
    monkeypatch.setattr(cli, "PW_FILE", prod_pw)
    monkeypatch.setattr(cli.sys, "stdin", __import__("io").StringIO("temp-password-123456\n"))
    sd = tmp_path / "tmpstate"
    assert cli.main(["--state-dir", str(sd), "passwd"]) == 0
    assert prod_pw.read_text() == "PROD\n" and check_password("temp-password-123456", (sd / "gateway.pw").read_text())


def test_key_is_inert_until_terminal_write_and_audited_before_it_exists(tmp_path):
    # Red when: the key is active as soon as it's persisted (a kill midway would leave an active key nobody received), or the audit comes after persisting
    from gideon.mcpgw import cli
    gw, st, *_ = make(tmp_path)
    seen = {}

    class Peek(_Tty):
        def write(self, s):
            super().write(s)
            k = self.key()
            d = State(st.root).d
            seen["live"] = State(st.root).lookup(k, "access")
            seen["pending"] = [v.get("pending") for v in d["keys"].values()]
            seen["audit"] = [json.loads(x)["ev"] for x in st.audit_path.read_text().splitlines()]
    t = Peek()
    assert cli.issue_key(st, S.load_config(), "muse", "", pw_file=tmp_path / "pw", ask=lambda: PW, open_tty=lambda: t) == 0
    assert seen == {"live": None, "pending": [True], "audit": ["key_issued"]}
    assert rpc(gw, t.key(), "ping").status == 200


def test_state_dir_tilde_is_expanded_the_same_for_check_and_use(tmp_path, monkeypatch):
    # Red when: the check uses expanduser but State uses the raw value → '~/…' is judged production (production passphrase) yet a literal '~' dir is created in the cwd
    from gideon.mcpgw import cli
    home = tmp_path / "home"
    (home / "st").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "STATE_DIR", home / "st")
    prod_pw = tmp_path / "prod.pw"
    prod_pw.write_text("PROD\n")
    monkeypatch.setattr(cli, "PW_FILE", prod_pw)
    assert cli.main(["--state-dir", "~/st", "kill"]) == 0
    assert (home / "st" / "KILL").exists() and not (tmp_path / "~").exists()
    monkeypatch.setattr(cli.sys, "stdin", __import__("io").StringIO("temp-password-123456\n"))
    assert cli.main(["--state-dir", "~/tmpst", "passwd"]) == 0
    assert prod_pw.read_text() == "PROD\n" and (home / "tmpst" / "gateway.pw").exists() and not (tmp_path / "~").exists()
