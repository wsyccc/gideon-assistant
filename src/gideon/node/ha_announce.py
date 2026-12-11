# -*- coding: utf-8 -*-
"""Runs on the HA host: have the studio Echo (alexa_media) speak one English sentence via announce. The token is read only inside this process and never printed.

Args: {"message": "short English sentence"}
Hard scope: the only write call is POST /services/notify/alexa_media_echo_dot with data.type fixed to announce (with chime;
type=tts with Chinese returns 200 but stays silent -- Alexa has no Mandarin). Message must be printable ASCII, <= 200 chars.
Reads media_player.echo_dot first: unavailable / unknown / unreadable -> call = offline (not called).
Readback: HA cannot read volume / do-not-disturb on an Echo and never reports playing, so 'played' is not a usable signal; success is
'service HTTP 2xx' + 'no new alexa_media ERROR lines in the HA error log after the call' (log unreadable -> log = unknown, not a failure).
call = ok / rejected (HA 4xx, explicitly refused, not played; 5xx counts as unknown) / offline (Echo offline, not called) / unknown (timeout / disconnect, may have played).
Prints JSON on the last line, never the token; the top-level error key means only 'the script itself failed' (_remote relies on that); call details go in detail.
"""
from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.request

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
BASE = "http://supervisor/core/api"
ENTITY = "media_player.echo_dot"
SERVICE = "/services/notify/alexa_media_echo_dot"
MAX_CHARS = 200
LOG_WAIT = 4
T_STATE, T_LOG, T_CALL = 10, 15, 40
STEP_BUDGET = T_STATE + 2 * T_LOG + T_CALL + LOG_WAIT   # 84 s; the connector's remote timeout must be larger
OFFLINE = ("unavailable", "unknown", None, "")


def _http(path, data=None, timeout=30):
    with open(TOKEN_FILE) as fh:
        token = fh.read().strip()
    headers = {"Authorization": "Bearer " + token}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def ascii_ok(msg) -> bool:
    return (isinstance(msg, str) and bool(msg.strip()) and len(msg) <= MAX_CHARS
            and all(32 <= ord(c) < 127 for c in msg))


def alexa_errors(log_text: str) -> int:
    return sum(1 for ln in log_text.splitlines() if "ERROR" in ln and "alexa_media" in ln)


def announce(message, http=_http, sleep=time.sleep) -> dict:
    out = {"entity_id": ENTITY, "call": "unknown"}
    try:
        st = json.loads(http("/states/" + ENTITY, None, T_STATE)).get("state")
    except Exception as e:  # state unreadable = online status unknown; treat as offline, don't call
        st = None
        out["state_error"] = type(e).__name__
    out["state"] = st
    if st in OFFLINE:
        out["call"] = "offline"
        return out
    try:
        before = alexa_errors(http("/error_log", None, T_LOG))
    except Exception:  # unreadable log doesn't block the announce; readback just has one fewer check
        before = None
    try:
        http(SERVICE, {"message": message, "data": {"type": "announce"}}, T_CALL)
        out["call"] = "ok"
    except urllib.error.HTTPError as e:   # 4xx = HA refused, not played; 5xx = may have reached Amazon, unknown
        out["call"] = "rejected" if 400 <= e.code < 500 else "unknown"
        out["detail"] = "HTTP %s" % e.code
        return out
    except Exception as e:  # timeout / disconnect: request may have taken effect
        out["detail"] = type(e).__name__
        return out
    out["log"] = "unknown"
    if before is not None:
        sleep(LOG_WAIT)
        try:
            after = alexa_errors(http("/error_log", None, T_LOG))
            out["log"] = "clean" if after <= before else "alexa_error"
            out["new_errors"] = max(after - before, 0)
        except Exception:  # second log read failed: log stays unknown
            pass
    return out


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    msg = p.get("message")
    if not ascii_ok(msg):
        return {"error": "message must be non-empty printable ASCII (English), <= %d chars" % MAX_CHARS}
    return announce(msg)


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:  # always print one JSON line back to the caller, even on failure
        out = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(out, ensure_ascii=False))
