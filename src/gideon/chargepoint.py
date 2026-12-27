# -*- coding: utf-8 -*-
"""ChargePoint driver-account read-only client: reads "charging now? / this session / station pricing / session history"
with the owner's account.

- Uses the backend HTTP API behind the mobile app / driver.chargepoint.com (same endpoints as open-source python-chargepoint
  2.3.2), stdlib urllib only. ⛔ No third-party dependencies, ⛔ no browser automation. The official Web Services API is only
  for station owners / fleets, not individual drivers (see "Existing options evaluated" in the design doc).
- **Read-only**: only discovery / user_status / driver-bff session detail / station info / charging_activity / password login;
  `_raw` enforces the `READ_PATHS` allowlist, ⛔ start / stop session, home-charger config etc. are always refused.
- The session token (cookie `coulomb_sess`) is cached only on the server at 600 in `<state dir>/chargepoint/session`,
  ⛔ never in the secrets table / logs / argv; a new token in any response is written back. On expiry (401) → first check the
  secret `chargepoint.coulomb_sess` (copied from a browser by the owner, imported once per sha256), then one password login with
  `chargepoint.login` ({"username","password"}); DataDome captcha / login failure → back off (captcha 24h, other 6h), returning
  blocked meanwhile. ⛔ Never hammer the login endpoint (it escalates bot detection).
Design doc `docs/design/chargepoint.md`.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

DISCOVERY = "https://discovery.chargepoint.com/discovery/v3/globalconfig"
USER_AGENT = "python-chargepoint/2.3.2"      # measured: with a token, this UA is not blocked by DataDome
COOKIE = "coulomb_sess"
LOGIN_SECRET = "chargepoint.login"
COOKIE_SECRET = "chargepoint.coulomb_sess"
TIMEOUT = 20
BACKOFF_CAPTCHA = timedelta(hours=24)
BACKOFF_FAIL = timedelta(hours=6)
#: Read-only endpoint allowlist (URL path must contain one); ⛔ startsession / stopSession / hcpo home-charger config are excluded
READ_PATHS = ("/discovery/v3/globalconfig", "/map-prod/v2", "/map-prod/v3/station/info", "/driver-bff/v1/sessions/",
              "/v1/user/login")

#: http(method, url, headers, body_bytes|None) → (status, [raw Set-Cookie…], body_bytes)
Http = Callable[[str, str, dict, "bytes | None"], "tuple[int, list[str], bytes]"]


class CPError(Exception):
    """kind: auth (token expired) / captcha (DataDome block) / blocked (login backoff) / login (password login failed) /
    nocreds (no account in secrets) / http (other status) / net (network) / parse (unreadable response)."""

    def __init__(self, kind: str, msg: str):
        super().__init__(f"{kind}: {msg}")
        self.kind = kind


#: These kinds need owner action (new cookie / fix account); the rest are transient
NEEDS_ALEX = frozenset({"captcha", "blocked", "login", "nocreds"})


def cache_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "chargepoint" / "session"


def urllib_http(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, list[str], bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.headers.get_all("Set-Cookie") or [], r.read()
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get_all("Set-Cookie") if e.headers else None) or [], e.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise CPError("net", f"{type(e).__name__} {str(e)[:120]}") from None


def _cookie_from(set_cookies: list[str]) -> str | None:
    for raw in set_cookies:
        first = raw.split(";", 1)[0].strip()
        if first.startswith(COOKIE + "="):
            v = first[len(COOKIE) + 1:].strip().strip('"')
            return v or None
    return None


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _secret(name: str) -> str | None:
    """Fetch from the secret store (in memory only, ⛔ never printed / written); missing entry → None,
    store unreachable → CPError(nocreds)."""
    from . import secretstore
    try:
        return secretstore.get(name)
    except Exception as e:
        # Missing-entry markers of secretstore.SecretError (original Chinese wording kept alongside English).
        if any(m in str(e).lower() for m in ("库里没有", "not in store", "not found", "no such secret")):
            return None
        raise CPError("nocreds", f"reading secret {name} failed: {type(e).__name__}") from None


class Client:
    def __init__(self, http: Http = urllib_http, path: Path | None = None,
                 secret: Callable[[str], str | None] = _secret, now: Callable[[], datetime] | None = None):
        self.http, self.path, self.secret = http, path or cache_path(), secret
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.calls: list[str] = []

    # ---- local cache ----
    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, d: dict) -> None:
        _write_private(self.path, json.dumps(d, ensure_ascii=False))

    def _creds(self) -> dict:
        raw = self.secret(LOGIN_SECRET)
        if not raw:
            raise CPError("nocreds", f"secret {LOGIN_SECRET} missing")
        try:
            d = json.loads(raw)
            if not isinstance(d, dict) or not d.get("username"):
                raise ValueError
            return d
        except ValueError:
            raise CPError("nocreds", f"{LOGIN_SECRET} is not {{\"username\",\"password\"}} JSON") from None

    # ---- HTTP ----
    def _raw(self, method: str, url: str, body: dict | None, token: str | None,
             region: str | None) -> tuple[int, list[str], bytes]:
        path = url.split("?", 1)[0]
        if not any(p in path for p in READ_PATHS):
            raise CPError("http", f"not in read-only allowlist, refused: {path}")
        headers = {"user-agent": USER_AGENT, "accept": "application/json"}
        if body is not None:
            headers["content-type"] = "application/json"
        if token:
            headers["cookie"] = f"{COOKIE}={token}"
            headers["cp-session-type"] = "CP_SESSION_TOKEN"
            headers["cp-session-token"] = token
        if region:
            headers["cp-region"] = region
        self.calls.append(f"{method} {path}")
        data = json.dumps(body).encode() if body is not None else None
        return self.http(method, url, headers, data)

    @staticmethod
    def _captcha(status: int, raw: bytes) -> bool:
        if status != 403:
            return False
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            return False
        return isinstance(d, dict) and "url" in d

    def _endpoints(self, c: dict) -> dict:
        if c.get("endpoints") and c.get("region"):
            return c
        user = self._creds()["username"]
        st, _, raw = self._raw("POST", DISCOVERY, {"username": user}, None, None)
        if st != 200:
            raise CPError("http", f"discovery {st}")
        try:
            g = json.loads(raw)
            eps = {k: (v.get("value") if isinstance(v, dict) else v) for k, v in g["endPoints"].items()}
            c["endpoints"] = {k: eps[k] for k in ("mapcache_endpoint", "internal_api_gateway_endpoint", "sso_endpoint")}
            c["region"] = g["region"]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise CPError("parse", "unreadable discovery response") from None
        self.save(c)
        return c

    def _login(self, c: dict) -> None:
        """Renew an expired token: first a new cookie placed in the secrets by the owner (imported once per sha256), then one
        password login; failures set a backoff, during which we return blocked. ⛔ Never hammer the login endpoint."""
        now = self.now()
        until = c.get("login_block_until")
        if until and datetime.fromisoformat(until) > now:
            raise CPError("blocked", f"login backoff until {until} ({c.get('login_err', '')})")
        pasted = (self.secret(COOKIE_SECRET) or "").strip()
        if pasted:
            digest = hashlib.sha256(pasted.encode()).hexdigest()
            if digest != c.get("pasted_sha"):
                c.update(token=pasted, pasted_sha=digest, token_from="secret", token_at=now.isoformat(timespec="seconds"))
                c.pop("login_block_until", None)
                self.save(c)
                return
        creds = self._creds()
        if not creds.get("password"):
            raise CPError("nocreds", f"{LOGIN_SECRET} has no password")
        url = c["endpoints"]["sso_endpoint"].rstrip("/") + "/v1/user/login"
        st, cookies, raw = self._raw("POST", url, {"username": creds["username"], "password": creds["password"]},
                                     None, None)
        tok = _cookie_from(cookies)
        if st == 200 and tok:
            c.update(token=tok, token_from="login", token_at=now.isoformat(timespec="seconds"))
            c.pop("login_block_until", None)
            c.pop("login_err", None)
            self.save(c)
            return
        kind = "captcha" if self._captcha(st, raw) else "login"
        c["token"] = None
        c["login_block_until"] = (now + (BACKOFF_CAPTCHA if kind == "captcha" else BACKOFF_FAIL)).isoformat(
            timespec="seconds")
        c["login_err"] = f"{kind} {st}"
        self.save(c)
        raise CPError(kind, f"password login {st}" + (" (DataDome captcha)" if kind == "captcha" else ""))

    def request(self, method: str, base_key: str, path: str, body: dict | None = None) -> dict:
        """Call once with the token; 401 → renew and retry once (only once). A new token in any response is written back to the cache."""
        c = self._endpoints(self.load())
        url = c["endpoints"][base_key].rstrip("/") + "/" + path.lstrip("/")
        for attempt in (1, 2):
            if not c.get("token"):
                self._login(c)
            st, cookies, raw = self._raw(method, url, body, c.get("token"), c["region"])
            if st == 401:
                c["token"] = None
                self.save(c)
                if attempt == 2:
                    raise CPError("auth", "still 401 after token renewal")
                continue
            if self._captcha(st, raw):
                raise CPError("captcha", f"{method} {path.split('?')[0]} blocked by DataDome")
            new = _cookie_from(cookies)
            if new and new != c.get("token"):
                c["token"] = new
            c["last_ok"] = self.now().isoformat(timespec="seconds")
            self.save(c)
            if st != 200:
                raise CPError("http", f"{method} {path.split('?')[0]} {st}")
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                raise CPError("parse", f"{path.split('?')[0]} is not JSON") from None
        raise CPError("auth", "unreachable")  # pragma: no cover

    # ---- read-only queries ----
    def user_status(self) -> dict | None:
        """Charging now? yes → {"session_id", "start" (UTC iso), "device_id", "state"}; no → None."""
        d = self.request("POST", "mapcache_endpoint", "v2", {"user_status": {"mfhs": {}}})
        us = d.get("user_status") if isinstance(d, dict) else None
        if not isinstance(us, dict):
            raise CPError("parse", "user_status missing")
        ch = us.get("charging")
        if not ch:
            return None
        try:
            sid = int(ch["sessionId"])
            start = ch.get("startTimeUTC")
            start_iso = datetime.fromtimestamp(float(start), timezone.utc).isoformat(timespec="seconds") if start else None
        except (KeyError, TypeError, ValueError):
            raise CPError("parse", "unreadable user_status.charging") from None
        stations = ch.get("stations") or []
        dev = stations[0].get("deviceId") if stations and isinstance(stations[0], dict) else None
        return {"session_id": sid, "start": start_iso, "device_id": dev, "state": ch.get("state")}

    def session(self, session_id: int) -> dict:
        """Session detail (driver-bff charging_status, same shape as each charging_activity entry): device_id / start_time (ms) /
        current_charging / charging_time / session_time (ms) / energy_kwh / power_kw / total_amount / payment_completed /
        company_name / device_name / address1 / city。"""
        d = self.request("POST", "internal_api_gateway_endpoint", f"driver-bff/v1/sessions/{int(session_id)}",
                         {"charging_status": {"session_id": int(session_id), "mfhs": []}})
        s = d.get("charging_status") if isinstance(d, dict) else None
        if not isinstance(s, dict) or "error" in s or "error_message" in s:
            raise CPError("parse", "charging_status missing / has error")
        return s

    def station(self, device_id: int) -> dict:
        return self.request("GET", "mapcache_endpoint", f"v3/station/info?deviceId={int(device_id)}&use_cache=false")

    def activity(self, page_size: int = 10) -> list[dict]:
        d = self.request("POST", "mapcache_endpoint", "v2", {"charging_activity_monthly": {"page_size": int(page_size)}})
        m = (d.get("charging_activity_monthly") if isinstance(d, dict) else None) or {}
        return [s for mon in m.get("month_info") or [] for s in mon.get("sessions") or []]


# ---------------- pricing ----------------

# Keys that don't affect cost: currency, price examples, priceSetBy (who set the price, a label only)
INFO_KEYS = frozenset({"currencyCode", "estimatedFeeOptions", "priceSetBy"})


def parse_price(sp: dict | None) -> dict:
    """station_price → the rules we know how to compute:
    {"currency", "energy": {"per": "HOUR"|"KWH", "amount"} | None, "service": per-session fee, "free_s": free parking seconds
     (None = no parking-fee rule, no extra charge however long), "park_rate": per hour after the free period, "guest": non-member
     per session, "unknown": [unreadable items], "ok": all understood}. Unreadable items are listed as is, ⛔ no guessing; with
     ok=False the caller must not use it for cost / timing. `unknown` entries end up in family-facing text, so they stay Chinese."""
    out: dict = {"currency": "", "energy": None, "service": 0.0, "free_s": None, "park_rate": None,
                 "guest": None, "unknown": [], "ok": False}
    if not isinstance(sp, dict) or not any(k not in INFO_KEYS and v not in (None, {}, [], "") for k, v in sp.items()):    # only currency / labels left = no pricing info (⛔ treat as free)
        out["unknown"].append("没有计价信息")
        return out
    out["currency"] = str(sp.get("currencyCode") or "")
    for key, val in sp.items():
        if key in INFO_KEYS:
            continue
        if key == "energyFee":
            ff = val.get("fixedFee") if isinstance(val, dict) else None
            if isinstance(ff, dict) and str(ff.get("unit", "")).upper() in ("HOUR", "KWH") and set(val) == {"fixedFee"}:
                out["energy"] = {"per": str(ff["unit"]).upper(), "amount": float(ff.get("amount") or 0)}
            else:
                out["unknown"].append("energyFee(分时 / 阶梯电费)")
        elif key == "parkingFee":
            db = val.get("durationBasedFee") if isinstance(val, dict) else None
            init = (db or {}).get("initialFee") or {}
            nxt = (db or {}).get("nextFee") or {}
            if not (isinstance(db, dict) and set(val) == {"durationBasedFee"} and set(db) <= {"initialFee", "nextFee"}
                    and str(nxt.get("unit", "")).upper() == "HOUR"):
                out["unknown"].append("parkingFee")
            elif init and not (str(init.get("unit", "")).upper() == "HOUR" and float(init.get("amount") or 0) == 0
                               and int(init.get("duration") or 0) > 0):
                out["unknown"].append("parkingFee(起步收费)")
            else:
                out["free_s"] = int(init.get("duration") or 0)
                out["park_rate"] = float(nxt.get("amount") or 0)
        elif key == "serviceFee":
            if isinstance(val, dict) and str(val.get("unit", "")).upper() == "SESSION":
                out["service"] = float(val.get("amount") or 0)
            else:
                out["unknown"].append("serviceFee")
        elif key == "guestFee":
            out["guest"] = float(val.get("amount") or 0) if isinstance(val, dict) else None
        elif key == "taxes":
            if val:
                out["unknown"].append("taxes")
        elif val not in (None, {}, [], ""):
            out["unknown"].append(str(key))
    out["ok"] = not out["unknown"]
    return out


def free_until(price: dict, cp_start: datetime) -> datetime | None:
    """Unplug-by time with no extra fee: end of the free parking period; no parking fee / unreadable → None."""
    if not price.get("ok") or price.get("free_s") is None or not price.get("park_rate"):
        return None
    return cp_start + timedelta(seconds=price["free_s"])


def estimate(price: dict, charging_h: float, session_h: float, kwh: float | None = None) -> float | None:
    """Estimated total by the rules; unreadable / per-kWh without energy → None. Matched 32 real sessions within 0.03
    (charging hours × 2 + 0.25 + hours over 3h × 3)."""
    if not price.get("ok"):
        return None
    total = price.get("service") or 0.0
    e = price.get("energy")
    if e:
        if e["per"] == "HOUR":
            total += max(charging_h, 0) * e["amount"]
        elif kwh is None:
            return None
        else:
            total += max(kwh, 0) * e["amount"]
    if price.get("free_s") is not None and price.get("park_rate"):
        total += max(session_h - price["free_s"] / 3600, 0) * price["park_rate"]
    return round(total, 2)


def describe(price: dict) -> str:
    """One-line pricing summary for the family push (Chinese by design); unreadable items say "see the app"."""
    cur = price.get("currency") or ""
    bits = []
    e = price.get("energy")
    if e:
        bits.append(f"充电 {e['amount']:g} {cur}/{'小时' if e['per'] == 'HOUR' else '度'}")
    if price.get("service"):
        bits.append(f"每次 {price['service']:g} 服务费")
    if price.get("free_s") is not None:
        fh = price["free_s"] / 3600
        if price.get("park_rate"):
            bits.append(f"停车前 {fh:g} 小时免费、之后 {price['park_rate']:g} {cur}/小时" if fh else
                        f"占位 {price['park_rate']:g} {cur}/小时")
        else:
            bits.append("停车不另收费")
    elif price.get("ok"):
        bits.append("没有超时占位费")
    if price.get("unknown"):
        bits.append("没读懂:" + "、".join(price["unknown"]) + ",以 App 为准")
    return ",".join(bits) if bits else "计价读不到"


def main(argv: list[str] | None = None) -> int:
    """Ops entry: `seed --from-file F` imports a coulomb_sess copied from a browser into the local cache (read from a file,
    ⛔ never via argv / never printed); `check` calls user_status once with the cache and reports only reachability + whether
    charging (read-only)."""
    a = list(argv if argv is not None else sys.argv[1:])
    cl = Client()
    if a[:1] == ["seed"] and len(a) == 3 and a[1] == "--from-file":
        tok = Path(a[2]).read_text(encoding="utf-8").strip()
        if not tok:
            print("file is empty", file=sys.stderr)
            return 2
        c = cl.load()
        c.update(token=tok, token_from="seed", token_at=cl.now().isoformat(timespec="seconds"))
        c.pop("login_block_until", None)
        cl.save(c)
        print(f"imported, cache {cl.path}")
        return 0
    if a == ["check"]:
        try:
            us = cl.user_status()
        except CPError as e:
            print(f"unreachable: {e}")
            return 1
        print("ok; " + (f"charging: session {us['session_id']} station {us['device_id']} since {us['start']}" if us else "not charging"))
        return 0
    print("usage: python -m gideon.chargepoint seed --from-file <file> | check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
