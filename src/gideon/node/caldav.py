# -*- coding: utf-8 -*-
"""Runs on the HA host: talks to iCloud CalDAV directly.

The Apple app-specific password lives in the NAS secret table `icloud-caldav.pw`: the caller (`connectors/calendar_write.py`)
fetches it on the server and `_remote.run_node_script` injects it into `GIDEON_SECRETS` **via stdin along with the script source**
(never argv, never written to the HA disk); this script never prints or writes it. /config/secrets.yaml is no longer read.

Args (base64 JSON):
  {"op": "report", "calendar_url", "username", "start": "YYYYMMDDTHHMMSSZ", "end": ...}
  {"op": "get",    ..., "href"}
  {"op": "put",    ..., "href", "ics", "if_match": etag | null}   # if_match null -> If-None-Match: * (create only, never overwrite)
  {"op": "delete", ..., "href", "if_match": etag}
href must be under the calendar_url collection and end in .ics; calendar_url must be iCloud.
"""
from __future__ import annotations

import base64
import json
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

GIDEON_SECRETS = {}  # gideon:secrets -- run_node_script replaces this line with real values via stdin; do not change its form
NS = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:caldav"}
HOST_RE = re.compile(r"^https://[a-z0-9-]+\.icloud\.com(\.cn)?(:443)?/")


def secret():
    v = GIDEON_SECRETS.get("password") or ""
    if not v:
        raise KeyError("CalDAV password not received (must be injected from the secret table by run_node_script)")
    return v


def check(p):
    url = p.get("calendar_url", "")
    if not HOST_RE.match(url) or not url.endswith("/"):
        raise ValueError("calendar_url is not an iCloud calendar collection")
    href = p.get("href")
    if href is not None:
        path = urllib.parse.urlparse(url).path
        if not (href.startswith(path) and href.endswith(".ics") and "/../" not in href and href.count("/") == path.count("/")):
            raise ValueError("href is not under this calendar collection")
    return url


class Unsent(Exception):
    """The request surely never left (name not resolved / connection refused / TLS handshake incomplete): main prints not_sent and the caller may safely retry."""


def never_sent(e):
    """Failures only possible before a connection exists. ⛔ A bare "timed out" cannot tell connect from response timeout, so it does not count (a write may have reached iCloud)."""
    r = e.reason if isinstance(e, urllib.error.URLError) else e
    if isinstance(r, (socket.gaierror, ConnectionRefusedError)):
        return True
    return isinstance(r, OSError) and "handshake" in str(r).lower()      # ssl.SSLError is an OSError; a handshake timeout is TimeoutError("…handshake operation timed out")


def request(p, method, url, body=None, headers=None):
    auth = base64.b64encode((p["username"] + ":" + secret()).encode()).decode()
    h = {"Authorization": "Basic " + auth, "User-Agent": "gideon-caldav/1"}
    h.update(headers or {})
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers, r.read().decode("utf-8", "replace")      # HTTPMessage: case-insensitive keys
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, ssl.SSLError, socket.timeout, TimeoutError) as e:
        if never_sent(e):
            raise Unsent(str(e))
        raise


def absolute(url, href):
    u = urllib.parse.urlparse(url)
    return u.scheme + "://" + u.netloc + href


def op_report(p, url):
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            '<D:prop><D:getetag/><C:calendar-data/></D:prop>'
            '<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">'
            '<C:time-range start="%s" end="%s"/></C:comp-filter></C:comp-filter></C:filter>'
            '</C:calendar-query>') % (p["start"], p["end"])
    st, _, text = request(p, "REPORT", url, body, {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
    if st != 207:
        return {"error": "REPORT returned %s" % st}
    out = []
    for resp in ET.fromstring(text).findall("D:response", NS):
        href = resp.findtext("D:href", default="", namespaces=NS)
        etag = resp.findtext(".//D:getetag", default="", namespaces=NS)
        ics = resp.findtext(".//C:calendar-data", default="", namespaces=NS)
        if href.endswith(".ics"):
            out.append({"href": href, "etag": etag, "ics": ics})
    return {"resources": out}


def op_get(p, url):
    st, h, text = request(p, "GET", absolute(url, p["href"]))
    if st == 404:
        return {"found": False}
    if st != 200:
        return {"error": "GET returned %s" % st}
    return {"found": True, "etag": (h.get("ETag") or "") if h is not None else "", "ics": text}


def op_put(p, url):
    hdr = {"Content-Type": "text/calendar; charset=utf-8"}
    if p.get("if_match"):
        hdr["If-Match"] = p["if_match"]
    else:
        hdr["If-None-Match"] = "*"
    st, h, _ = request(p, "PUT", absolute(url, p["href"]), p["ics"], hdr)
    return {"status": st, "etag": (h.get("ETag") or "") if h is not None else "",
            "precondition_failed": st == 412, "ok": st in (200, 201, 204)}


def op_delete(p, url):
    if not p.get("if_match"):
        return {"error": "delete requires if_match"}
    st, _, _ = request(p, "DELETE", absolute(url, p["href"]), None, {"If-Match": p["if_match"]})
    return {"status": st, "ok": st in (200, 204), "precondition_failed": st == 412}


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    url = check(p)
    ops = {"report": op_report, "get": op_get, "put": op_put, "delete": op_delete}
    if p.get("op") not in ops:
        return {"error": "unknown op"}
    return ops[p["op"]](p, url)


if __name__ == "__main__":
    try:
        res = main()
    except Unsent as e:
        res = {"error": "Unsent: " + str(e)[:200], "not_sent": True}
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
