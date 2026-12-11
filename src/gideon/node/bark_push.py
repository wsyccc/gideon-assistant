# -*- coding: utf-8 -*-
"""Runs on the server: push to the owner's iPhone via the self-hosted bark-server. The device key is read from the env file only inside this process and never printed.

Two entry points (same send logic):
- run as a node script over SSH (`connectors/notify.py`): args {"title", "body", "group", "level": "passive|active|timeSensitive"},
  prints JSON on the last line, {"error": ...} on failure.
- services on the server import it and call `push(...)` directly (network monitor `services/home_network_monitor`): never raises,
  returns {"ok": True/False, ...}; the return value and error text never contain BARK_BASE / the device key.
Out of scope: pushing on behalf of others, copying the key, writing logs.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request

# Source of truth = secret table `bark.env`; read its 0600 cache (gideon is not importable here). No legacy .env fallback:
# missing cache = NO_CONFIG; fix with `bin/gideon secret refresh`.
ENV_FILE = os.path.expanduser("~/.config/gideon/bark.env")
LEVELS = ("passive", "active", "timeSensitive")
NO_CONFIG = "no Bark config on the server"


def env(path=None):
    out = {}
    with open(path or ENV_FILE, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            out[k.strip()] = v
    return out


def config(path=None):
    """-> (base, key); None if either is missing from the env file."""
    e = env(path)
    base, key = e.get("BARK_BASE", "").strip().rstrip("/"), e.get("BARK_DEVICE_KEY", "").strip()
    if not base or not key:
        return None
    return base, key


def _post(base, key, title, body, group, level, timeout=10, urlopen=None):
    payload = json.dumps({"device_key": key, "title": title, "body": body, "group": group,
                          "level": level}, ensure_ascii=False).encode()
    req = urllib.request.Request(base + "/push", data=payload, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with (urlopen or urllib.request.urlopen)(req, timeout=timeout) as r:
            data = json.load(r)
            status = r.status
    except urllib.error.HTTPError as err:
        return {"ok": False, "status": err.code, "reason": "bark-server rejected (HTTP %s)" % err.code}
    except Exception as err:  # noqa: BLE001 -- type name only: the message may contain the URL / key
        return {"ok": False, "reason": type(err).__name__}
    code = data.get("code") if isinstance(data, dict) else None
    if status == 200 and code == 200:
        return {"ok": True, "status": status, "code": code}
    return {"ok": False, "status": status, "code": code, "reason": "bark-server rejected (HTTP %s, code %s)" % (status, code)}


def push(title, body, group="gideon", level="passive", env_file=None, timeout=10, urlopen=None):
    """Send entry point for in-process callers on the server. Never raises; not accepted -> {"ok": False, ...} (caller keeps it for retry)."""
    if level not in LEVELS:
        return {"ok": False, "reason": "invalid level"}
    try:
        cfg = config(env_file)
    except Exception as err:  # noqa: BLE001 -- env file unreadable: report the type name only
        return {"ok": False, "reason": "cannot read Bark config (" + type(err).__name__ + ")"}
    if not cfg:
        return {"ok": False, "reason": NO_CONFIG}
    return _post(cfg[0], cfg[1], str(title), str(body), group or "gideon", level, timeout, urlopen)


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    level = p.get("level", "passive")
    if level not in LEVELS:
        return {"error": "invalid level"}
    title, body = str(p.get("title", ""))[:120], str(p.get("body", ""))[:1500]
    if not title and not body:
        return {"error": "empty message"}
    cfg = config()
    if not cfg:
        return {"error": NO_CONFIG}
    return _post(cfg[0], cfg[1], title, body, p.get("group") or "gideon", level)


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:120]}
    print(json.dumps(res, ensure_ascii=False))
