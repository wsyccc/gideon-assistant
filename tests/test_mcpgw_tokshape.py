"""Authorization shape diagnosis for /mcp 401 audits: detects surrogate values / quotes / duplicate Bearer / expiry etc., never includes the value."""
from __future__ import annotations

import json

import pytest

from gideon.mcpgw import tokshape as K

from tests.test_mcpgw import get_tokens, make, req

SURR = "hsurr:" + "Ab3_" * 8   # Vault surrogate shape: hsurr: + 32 chars


def call(gw, auth=None, extra=None, n_auth=0):
    h = {**({"authorization": auth} if auth is not None else {}), **(extra or {})}
    r = req("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(), {"content-type": "application/json", **h})
    r.n_auth = n_auth
    return gw.handle(r)


def last_unauth(st):
    evs = [json.loads(x) for x in st.audit_path.read_text().splitlines()]
    return [e for e in evs if e["ev"] == "unauthorized"][-1]


def test_surrogate_value_is_identified_without_logging_it(tmp_path):
    # Fails if: the audit cannot tell an hsurr: surrogate was received / the length is wrong / any slice of the value appears in the audit
    gw, st, *_ = make(tmp_path)
    assert call(gw, f"Bearer {SURR}").status == 401
    e = last_unauth(st)
    assert e["why"] == "bad_token"
    assert e["shape"] == {"hdr_len": 7 + len(SURR), "scheme": "bearer", "tok_len": 38, "kind": "hsurr", "body_len": 32, "urlsafe": True}
    raw = st.audit_path.read_text()
    assert "hsurr:" not in raw and "Ab3_" not in raw


@pytest.mark.parametrize("fmt, want", [
    ('Bearer "{k}"', {"quoted": True, "match": "clean_key"}),
    ("Bearer '{k}'", {"quoted": True, "match": "clean_key"}),
    ("Bearer Bearer {k}", {"dup_bearer": True, "inner_ws": True, "match": "clean_key"}),
    ("{k}", {"scheme": "raw", "match": "key"}),                    # no Bearer
    ("Bearer:{k}", {"scheme": "bearer_nospace", "match": "key"}),
    ("Bearer {k}x", {"gk_len_ok": False}),
])
def test_long_key_mistakes_are_named(tmp_path, fmt, want):
    # Fails if: a mis-pasted key (quotes / duplicate Bearer / missing Bearer / one extra char) is not distinguishable in the audit, or the audit leaks any slice of the key
    gw, st, *_ = make(tmp_path)
    key, _c = st.issue_key(profile="muse", name="Muse")
    assert call(gw, fmt.format(k=key)).status == 401
    e = last_unauth(st)
    for k, v in want.items():
        assert e["shape"].get(k) == v, (k, e["shape"])
    assert e["shape"]["kind"] == "gk"
    if "match" not in want:
        assert "match" not in e["shape"]
    raw = st.audit_path.read_text()
    assert key not in raw and key[3:15] not in raw


def test_outer_whitespace_is_shape_only_and_gateway_still_accepts(tmp_path):
    # Fails if: surrounding whitespace makes a key rejected (the gateway strips it) / shape does not report surrounding whitespace
    gw, st, *_ = make(tmp_path)
    key, _c = st.issue_key(profile="muse", name="Muse")
    assert call(gw, f"Bearer  {key} ").status == 200
    sh = K.shape(f" Bearer {key} ")
    assert sh["outer_ws"] and sh["kind"] == "gk" and sh["gk_len_ok"] is True


def test_pending_key_expired_access_and_refresh_as_bearer(tmp_path):
    # Fails if: an unactivated key / expired access token / refresh token sent as Bearer all show up as just bad_token
    gw, st, _calls, _al, clock = make(tmp_path)
    key, _c = st.issue_key(profile="muse", name="Muse", pending=True)
    call(gw, f"Bearer {key}")
    assert last_unauth(st)["shape"]["match"] == "pending_key"
    _cid, tk = get_tokens(gw, "owner")
    call(gw, f"Bearer {tk['refresh_token']}")
    assert last_unauth(st)["shape"]["match"] == "refresh_token"
    clock.t += 10 ** 6
    call(gw, f"Bearer {tk['access_token']}")
    assert last_unauth(st)["shape"]["match"] == "expired_access"
    raw = st.audit_path.read_text()
    assert tk["access_token"] not in raw and tk["refresh_token"] not in raw and key not in raw


def test_unknown_token_has_no_match_and_other_scheme_word_not_logged(tmp_path):
    # Fails if: any random value reports match / a non-Bearer scheme word (possibly the key) or another auth header's value enters the audit
    gw, st, *_ = make(tmp_path)
    call(gw, "Bearer " + "Z" * 43)
    e = last_unauth(st)
    assert "match" not in e["shape"] and e["shape"]["kind"] == "other" and e["shape"]["tok_len"] == 43
    call(gw, "Sekritword abc", {"x-api-key": "gk_" + "q" * 43})
    e = last_unauth(st)
    assert e["why"] == "no_token" and e["shape"]["scheme"] == "other" and e["shape"]["other_auth_hdrs"] == ["x-api-key"]
    raw = st.audit_path.read_text()
    assert "Sekritword" not in raw and "qqqq" not in raw and "ZZZZ" not in raw


def test_unlisted_auth_header_names_are_counted_not_logged(tmp_path):
    # Fails if: a header name outside the allowlist enters the audit verbatim (a name mis-pasted as token-<credential> would leak it)
    gw, st, *_ = make(tmp_path)
    call(gw, "Bearer x", {"token-gkSECRETpart123": "1", "x-api-key": "v"})
    sh = last_unauth(st)["shape"]
    assert sh["other_auth_hdrs"] == ["x-api-key"] and sh["other_auth_hdr_n"] == 1
    assert "secretpart" not in st.audit_path.read_text().lower()


def test_no_header_and_duplicate_headers(tmp_path):
    # Fails if: shape is missing without a header / two Authorization headers are not detected / proxy comma-merging is not detected
    gw, st, *_ = make(tmp_path)
    call(gw)
    assert last_unauth(st)["shape"] == {"hdr_len": 0, "scheme": "none"}
    call(gw, "Bearer " + SURR, n_auth=2)
    assert last_unauth(st)["shape"]["auth_headers"] == 2
    call(gw, f"Bearer {SURR}, Bearer {SURR}")
    sh = last_unauth(st)["shape"]
    assert sh["comma"] and sh["dup_bearer"]


def test_non_ascii_and_control_chars_flagged():
    # Fails if: zero-width or control characters from copy-paste are not detected
    sh = K.shape("Bearer gk_" + "a" * 42 + "​")
    assert sh["non_ascii"] and not sh["urlsafe"] and sh["gk_len_ok"] is True
    assert K.shape("Bearer gk_abc\x01")["ctrl"]


def test_http_shell_counts_duplicate_authorization_headers(tmp_path):
    # Fails if: the HTTP layer does not count Authorization headers (with two, the gateway sees only the last; the audit could not tell)
    import threading

    from gideon.mcpgw import server as S
    from tests.test_mcpgw import _raw
    gw, st, *_ = make(tmp_path)
    srv = S.make_http_server(gw, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        b = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        out = _raw(f"http://127.0.0.1:{srv.server_address[1]}",
                   b"POST /mcp HTTP/1.1\r\nHost: x\r\nConnection: close\r\nAuthorization: Bearer " + SURR.encode()
                   + b"\r\nAuthorization: Bearer zzz\r\nContent-Type: application/json\r\nContent-Length: " + str(len(b)).encode() + b"\r\n\r\n" + b)
        assert out.startswith(b"HTTP/1.1 401")
        assert last_unauth(st)["shape"]["auth_headers"] == 2
    finally:
        srv.shutdown()
        srv.server_close()
