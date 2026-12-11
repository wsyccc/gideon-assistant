# -*- coding: utf-8 -*-
"""FX: same-day CAD<->CNY from Frankfurter (ECB daily reference rates); results carry source URL and date and are stored in the registration record.
RMB = CNY. If unavailable, never invent a rate: raise FxError (registration then asks the owner for a CAD price directly). fetch is injectable (tests)."""
from __future__ import annotations

import json
import urllib.request

API = "https://api.frankfurter.dev/v1/latest?base={base}&symbols={sym}"
CODE = {"CAD": "CAD", "RMB": "CNY", "CNY": "CNY", "USD": "USD"}


class FxError(Exception):
    pass


def _http(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:  # fixed public https endpoint
            return r.read(20000).decode("utf-8", "replace")
    except (OSError, ValueError) as e:
        raise FxError(f"FX endpoint unreachable: {type(e).__name__}") from None


def rate(src: str, dst: str = "CAD", fetch=_http) -> dict:
    """-> {rate, date, source, src, dst}; 1 unit of src = rate units of dst. Same currency: rate=1."""
    s, d = CODE.get(src.upper()), CODE.get(dst.upper())
    if not s or not d:
        raise FxError(f"unknown currency: {src}/{dst}")
    if s == d:
        return {"rate": 1.0, "date": "", "source": "same-currency", "src": src, "dst": dst}
    url = API.format(base=s, sym=d)
    try:
        j = json.loads(fetch(url))
        r = float(j["rates"][d])
        day = str(j["date"])
    except FxError:
        raise
    except (ValueError, KeyError, TypeError):
        raise FxError("FX endpoint returned an unexpected format") from None
    if not r > 0:
        raise FxError("FX rate is not positive")
    return {"rate": r, "date": day, "source": url, "src": src, "dst": dst}


def to_cad(amount: float, cur: str, fetch=_http) -> tuple[float, dict]:
    fx = rate(cur, "CAD", fetch)
    return round(amount * fx["rate"], 2), fx
