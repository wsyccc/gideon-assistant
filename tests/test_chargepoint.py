# -*- coding: utf-8 -*-
"""ChargePoint read-only client. HTTP is always a fake (network seal); the pricing fixture is a real read of an example station.
`describe` output is family-facing text (Chinese by design)."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from gideon import chargepoint as CP

UTC = timezone.utc
NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
EPS = {"mapcache_endpoint": {"value": "https://mc-ca.chargepoint.com/map-prod/"},
       "internal_api_gateway_endpoint": {"value": "https://internal-api-ca.chargepoint.com"},
       "sso_endpoint": {"value": "https://sso-ca.chargepoint.com/api/"}}
# Real station_price (v3/station/info, read-only)
REAL_PRICE = {
    "currencyCode": "CAD",
    "energyFee": {"fixedFee": {"amount": 2.0, "unit": "HOUR"}},
    "parkingFee": {"durationBasedFee": {"initialFee": {"amount": 0.0, "unit": "HOUR", "duration": 10800},
                                        "nextFee": {"amount": 3.0, "unit": "HOUR"}}},
    "guestFee": {"amount": 1.0, "unit": "SESSION"},
    "serviceFee": {"amount": 0.25, "unit": "SESSION"},
    "estimatedFeeOptions": {"estimatedFeeForDurationList": [{"duration": 3600, "price": 0.25}], "defaultIndex": 1},
}
# (charging_time ms, session_time ms, paid CAD) of 32 real charging_activity sessions
REAL_SESSIONS = [
    (6245000, 9725000, 3.72), (10948000, 10959000, 6.45), (11230000, 11248000, 6.85), (5945000, 5969000, 3.54),
    (13581000, 13593000, 10.12), (11332000, 11351000, 7.0), (10221000, 10233000, 5.92), (10952000, 10973000, 6.47),
    (10902000, 10931000, 6.41), (12341000, 12711000, 8.69), (8566000, 14365000, 7.98), (7747000, 11060000, 4.77),
    (10408000, 10683000, 6.03), (5468000, 5480000, 3.28), (4726000, 6189000, 2.87), (5353000, 5374000, 3.22),
    (12334000, 12368000, 8.4), (10597000, 10617000, 6.14), (9995000, 10009000, 5.8), (6134000, 6494000, 3.66),
    (10313000, 10331000, 5.97), (8680000, 10643000, 5.07), (10746000, 10765000, 6.22), (12226000, 12244000, 8.24),
    (5888000, 6699000, 3.52), (10909000, 10923000, 6.41), (10494000, 10515000, 6.07), (10798000, 10821000, 6.26),
    (9538000, 9561000, 5.54), (8594000, 9273000, 5.02), (7254000, 7267000, 4.27), (10718000, 10743000, 6.2),
]
CREDS = json.dumps({"username": "w@example.com", "password": "pw-SECRET"})


class FakeHttp:
    """Replay by (method, path fragment); record each request url / headers / body."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, method, url, headers, body):
        self.seen.append({"method": method, "url": url, "headers": dict(headers),
                          "body": json.loads(body) if body else None})
        for (m, frag), resp in self.routes.items():
            if m == method and frag in url:
                r = resp.pop(0) if isinstance(resp, list) else resp
                return r if callable(r) is False else r(url, headers, body)
        raise AssertionError(f"no route for {method} {url}")


def ok(d, cookie=None):
    return 200, ([f"coulomb_sess={cookie}; Max-Age=7200; Path=/; Domain=.chargepoint.com"] if cookie else []), \
        json.dumps(d).encode()


def disc():
    return ok({"region": "NA-CA", "endPoints": EPS})


def client(tmp_path, routes, secrets=None, token="tok#1"):
    path = tmp_path / "cp" / "session"
    if token is not None:
        CP._write_private(path, json.dumps({"token": token}))
    secrets = {"chargepoint.login": CREDS, **(secrets or {})}
    http = FakeHttp(routes)
    return CP.Client(http=http, path=path, secret=lambda n: secrets.get(n), now=lambda: NOW), http


# ---------- pricing ----------

def test_real_price_parsed():
    # Fails if: parsing drops any of charging 2/h, service fee 0.25, free 3h, then 3/h, or marks the real pricing incomplete
    p = CP.parse_price(REAL_PRICE)
    assert p["ok"] and p["energy"] == {"per": "HOUR", "amount": 2.0}
    assert (p["service"], p["free_s"], p["park_rate"], p["currency"]) == (0.25, 10800, 3.0, "CAD")
    assert CP.describe(p) == "充电 2 CAD/小时,每次 0.25 服务费,停车前 3 小时免费、之后 3 CAD/小时"


def test_price_set_by_is_informational_not_unknown():
    # Red if: the station pricing having the extra priceSetBy marks it all incomplete → the unplug reminder falls back to a fixed 3h and the free period is lost
    p = CP.parse_price({**REAL_PRICE, "priceSetBy": "OWNER"})
    assert p["ok"] and p["unknown"] == [] and p["free_s"] == 10800 and p["park_rate"] == 3.0


def test_only_metadata_price_is_not_free():
    # Red if: stationPrice with only currency / priceSetBy counts as ok=True (taken as no idle fee → no unplug nudge, no fixed-3h fallback)
    p = CP.parse_price({"currencyCode": "CAD", "priceSetBy": "OWNER"})
    assert not p["ok"] and p["unknown"] and CP.free_until(p, NOW) is None
    assert not CP.parse_price({"currencyCode": "CAD", "priceSetBy": "OWNER", "taxes": []})["ok"]


def test_estimate_matches_32_real_sessions():
    # Fails if: the estimate formula changes (parking fee not by session time / service fee dropped / energy fee by session time) and no longer matches the 32 real payments
    p = CP.parse_price(REAL_PRICE)
    for ch, ss, paid in REAL_SESSIONS:
        assert abs(CP.estimate(p, ch / 3.6e6, ss / 3.6e6) - paid) <= 0.03, (ch, ss, paid)


def test_free_until_from_cp_start():
    # Fails if: the free period is not counted from the ChargePoint session start / a deadline is given without a parking fee
    p = CP.parse_price(REAL_PRICE)
    t0 = datetime(2026, 11, 14, 2, 0, tzinfo=UTC)
    assert CP.free_until(p, t0) == t0 + timedelta(hours=3)
    nopark = CP.parse_price({k: v for k, v in REAL_PRICE.items() if k != "parkingFee"})
    assert nopark["ok"] and CP.free_until(nopark, t0) is None
    assert "没有超时占位费" in CP.describe(nopark)


@pytest.mark.parametrize("bad", [
    {"energyFee": {"touFeeList": [{"day": "MON"}]}},                                  # time-of-use
    {"parkingFee": {"durationBasedFee": {"initialFee": {"amount": 1.0, "unit": "HOUR", "duration": 3600},
                                         "nextFee": {"amount": 3.0, "unit": "HOUR"}}}},   # fee from the start
    {"parkingFee": {"flatFee": {"amount": 5}}},                                        # unknown parking fee
    {"maxSessionFee": {"amount": 20}},                                                 # unknown fee item
    {"taxes": [{"name": "GST", "percent": 5}]},                                        # tax
])
def test_unknown_price_rules_not_ok(bad):
    # Fails if: unreadable fee rules are silently ignored (wrong unplug time / cost) instead of ok=False with the items listed
    p = CP.parse_price({"currencyCode": "CAD", **bad})
    assert not p["ok"] and p["unknown"]
    assert CP.free_until(p, NOW) is None and CP.estimate(p, 1, 1) is None
    assert "以 App 为准" in CP.describe(p)


def test_no_price_not_ok():
    # Fails if: a station without pricing is treated as free
    assert not CP.parse_price(None)["ok"] and not CP.parse_price({})["ok"]


# ---------- HTTP / token ----------

def test_user_status_charging_parsed_and_token_rotated(tmp_path):
    # Fails if: session id / start / station not parsed; a new token in the response not written back; cache not 600
    routes = {("POST", "discovery"): [disc()],
              ("POST", "map-prod/v2"): [ok({"user_status": {"charging": {
                  "sessionId": 881568123, "startTimeUTC": 1794529548, "state": "in_use",
                  "stations": [{"deviceId": 1000001, "name": "EPS0001"}]}}}, cookie="tok#2")]}
    c, http = client(tmp_path, routes)
    us = c.user_status()
    assert us == {"session_id": 881568123, "start": "2026-11-13T00:25:48+00:00", "device_id": 1000001, "state": "in_use"}
    assert c.load()["token"] == "tok#2"
    assert stat.S_IMODE(os.stat(c.path).st_mode) == 0o600
    h = http.seen[-1]["headers"]
    assert h["cookie"] == "coulomb_sess=tok#1" and h["cp-session-token"] == "tok#1" and h["cp-region"] == "NA-CA"


def test_not_charging_is_none(tmp_path):
    # Fails if: an empty user_status counts as charging / raises
    c, _ = client(tmp_path, {("POST", "discovery"): [disc()], ("POST", "map-prod/v2"): [ok({"user_status": {}})]})
    assert c.user_status() is None


def test_401_imports_pasted_cookie_once_then_retries(tmp_path):
    # Fails if: after expiry the new cookie the owner put in secrets is not used / the same cookie is re-imported after it expires
    routes = {("POST", "discovery"): [disc()],
              ("POST", "map-prod/v2"): [(401, [], b""), ok({"user_status": {}}), (401, [], b""),
                                        (403, [], json.dumps({"url": "https://geo.captcha-delivery.com/x"}).encode())],
              ("POST", "v1/user/login"): [(403, [], json.dumps({"url": "https://geo.captcha-delivery.com/x"}).encode())]}
    c, http = client(tmp_path, routes, secrets={"chargepoint.coulomb_sess": "pasted#9\n"})
    assert c.user_status() is None
    assert c.load()["token"] == "pasted#9" and c.load()["token_from"] == "secret"
    assert http.seen[-1]["headers"]["cookie"] == "coulomb_sess=pasted#9"
    with pytest.raises(CP.CPError) as e:       # expired again: same cookie not re-imported, password login → captcha
        c.user_status()
    assert e.value.kind == "captcha"
    assert [s["url"].split("/")[-1] for s in http.seen].count("login") == 1


def test_password_login_on_401(tmp_path):
    # Fails if: no automatic password login after 401 / the login token is not used / not written to the cache
    routes = {("POST", "discovery"): [disc()],
              ("POST", "map-prod/v2"): [(401, [], b""), ok({"user_status": {}})],
              ("POST", "v1/user/login"): [ok({}, cookie="fresh#1")]}
    c, http = client(tmp_path, routes)
    assert c.user_status() is None
    login = [s for s in http.seen if s["url"].endswith("/v1/user/login")][0]
    assert login["body"] == {"username": "w@example.com", "password": "pw-SECRET"}
    assert http.seen[-1]["headers"]["cookie"] == "coulomb_sess=fresh#1" and c.load()["token"] == "fresh#1"


def test_captcha_login_backs_off_and_does_not_retry(tmp_path):
    # Fails if: after a DataDome block every tick hits the login endpoint (escalating bot detection) instead of blocked for 24h
    cap = (403, [], json.dumps({"url": "https://geo.captcha-delivery.com/x"}).encode())
    routes = {("POST", "discovery"): [disc()], ("POST", "map-prod/v2"): [(401, [], b"")],
              ("POST", "v1/user/login"): [cap]}
    c, http = client(tmp_path, routes)
    with pytest.raises(CP.CPError) as e:
        c.user_status()
    assert e.value.kind == "captcha"
    n = len(http.seen)
    with pytest.raises(CP.CPError) as e:
        c.user_status()
    assert e.value.kind == "blocked" and len(http.seen) == n        # no request sent at all
    assert c.load()["login_block_until"] == (NOW + timedelta(hours=24)).isoformat(timespec="seconds")


def test_no_creds_is_nocreds(tmp_path):
    # Fails if: a missing account in secrets raises some other exception (caller cannot tell the owner must fill it in)
    c, _ = client(tmp_path, {}, token=None)
    c.secret = lambda n: None
    with pytest.raises(CP.CPError) as e:
        c.user_status()
    assert e.value.kind == "nocreds"


def test_password_never_in_cache_or_errors(tmp_path):
    # Fails if: password / token land outside the local cache (cache holds the token only, never the password) or in exception text
    routes = {("POST", "discovery"): [disc()], ("POST", "map-prod/v2"): [(401, [], b"")],
              ("POST", "v1/user/login"): [(400, [], b"bad")]}
    c, _ = client(tmp_path, routes)
    with pytest.raises(CP.CPError) as e:
        c.user_status()
    assert "pw-SECRET" not in str(e.value) and "pw-SECRET" not in c.path.read_text()
    assert e.value.kind == "login"


def test_write_endpoints_refused(tmp_path):
    # Fails if: the read-only allowlist is loosened to allow stopSession / startsession / home-charger config
    c, http = client(tmp_path, {("POST", "discovery"): [disc()]})
    c._endpoints(c.load())
    for path in ("account/v1/driver/station/stopSession", "account/v1/driver/station/startsession",
                 "hcpo-charger-management/api/v1/configuration/chargers/1/led-brightness"):
        with pytest.raises(CP.CPError):
            c._raw("POST", "https://account-ca.chargepoint.com/" + path, {}, "t", "NA-CA")
    assert all("discovery" in s["url"] for s in http.seen)


def test_session_detail_and_station(tmp_path):
    # Fails if: wrong session-detail / station-info endpoint or body, or a session with error treated as normal
    det = {"charging_status": {"session_id": 1, "current_charging": "done", "total_amount": 3.72,
                               "payment_completed": True}}
    routes = {("POST", "discovery"): [disc()], ("POST", "driver-bff/v1/sessions/1"): [ok(det), ok({"charging_status": {"error": "x"}})],
              ("GET", "v3/station/info"): [ok({"stationPrice": REAL_PRICE})]}
    c, http = client(tmp_path, routes)
    assert c.session(1)["total_amount"] == 3.72
    assert http.seen[-1]["body"] == {"charging_status": {"session_id": 1, "mfhs": []}}
    with pytest.raises(CP.CPError):
        c.session(1)
    assert CP.parse_price(c.station(1000001)["stationPrice"])["ok"]
    assert "deviceId=1000001" in http.seen[-1]["url"]


def test_net_error_kind(tmp_path):
    # Fails if: network errors are not kind net (the caller would wrongly ask the owner to act)
    def boom(*a):
        raise CP.CPError("net", "timeout")
    c = CP.Client(http=boom, path=tmp_path / "s", secret=lambda n: CREDS, now=lambda: NOW)
    with pytest.raises(CP.CPError) as e:
        c.user_status()
    assert e.value.kind == "net" and "net" not in CP.NEEDS_ALEX


def test_seed_cli_reads_file_not_argv(tmp_path, monkeypatch, capsys):
    # Fails if: seed prints the token / cache not 600
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "tok"
    f.write_text("abc#def\n")
    assert CP.main(["seed", "--from-file", str(f)]) == 0
    out = capsys.readouterr().out
    assert "abc#def" not in out
    p = CP.cache_path()
    assert json.loads(p.read_text())["token"] == "abc#def" and stat.S_IMODE(os.stat(p).st_mode) == 0o600
