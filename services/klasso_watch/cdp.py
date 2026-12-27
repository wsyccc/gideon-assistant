# -*- coding: utf-8 -*-
"""Minimal Chrome DevTools Protocol client (stdlib only): connects over an ssh tunnel to Gideon's dedicated ego browser
instance on friday.

Does only three things: list tabs, navigate, read page text / screenshots. Never reads cookies, clicks or fills forms;
the login session lives only in the dedicated instance's profile directory.
WebSocket frames are hand-written per RFC 6455 (client frames must be masked); good enough, not a general implementation.
"""
from __future__ import annotations

import atexit
import fcntl
import base64
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from urllib.parse import quote


class CDPError(RuntimeError):
    pass


# Page.click(wait_hit=…): element (or a descendant) is on top at its center -> [x, y]; something else on top -> false; element gone -> null
HIT_JS = """(()=>{const e=%s; if(!e) return null; const b=e.getBoundingClientRect(); const x=b.x+b.width/2, y=b.y+b.height/2;
    const h=document.elementFromPoint(x,y); return h&&e.contains(h)?[x,y]:false})()"""
HIT_POLL_S = 0.15
HIT_STABLE_S = 0.6     # hit must stay on the element with unchanged coordinates this long before clicking: right after scrolling the list may still re-layout / swap nodes, so press and release could land on different nodes


class WS:
    def __init__(self, host: str, port: int, path: str, timeout: float = 20.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("websocket handshake closed")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise CDPError("websocket handshake failed: " + buf.split(b"\r\n", 1)[0].decode(errors="replace"))
        self._rest = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            if self._rest:
                take, self._rest = self._rest[:n - len(out)], self._rest[n - len(out):]
                out += take
                continue
            chunk = self.sock.recv(max(4096, n - len(out)))
            if not chunk:
                raise CDPError("websocket connection closed by peer")
            self._rest = chunk
        return out

    def send(self, text: str) -> None:
        data = text.encode()
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        msg = b""
        while True:
            b0, b1 = tuple(self._read(2))
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)          # server frames are unmasked
            op = b0 & 0x0F
            if op == 0x8:
                raise CDPError("websocket closed by peer")
            if op in (0x9, 0xA):
                continue
            msg += payload
            if b0 & 0x80:
                return msg.decode()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _http(port: int, path: str, method: str = "GET", timeout: float = 15.0):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def close_tab(port: int, tab_id: str) -> bool:
    """GET /json/close/<id>; returns False if it cannot close (never raises: the cleanup path must not blow up)."""
    try:
        _http(port, "/json/close/" + tab_id, timeout=10).read()
        return True
    except (OSError, ValueError):
        return False


def list_pages(port: int) -> list[dict]:
    return [t for t in json.load(_http(port, "/json")) if t.get("type") == "page"]


# ---- tab ledger: owned_tab records targetId + open time + task name; the patrol closes ledger tabs past TTL + orphans outside the ledger
TAB_TTL_S = 20 * 60
ORPHAN_TTL_S = 30 * 60      # tabs outside the ledger (pop-ups / tabs of killed processes) are closed this long after first seen
TAB_LIMIT = 5               # > 5 page tabs -> system alert (service.silent, deduped 24h by the executor)
BODY_TRIES = 3              # net_bodies tries a response body at most this many times (once per harvest) before giving up


def ledger_path() -> str:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return os.path.join(base, "cdp", "tabs.json")


def _seen_path(ledger: str) -> str:
    """First-seen times of tabs outside the ledger; lives next to the ledger."""
    return os.path.join(os.path.dirname(ledger), "seen.json")


def _ledger_load(path: str) -> dict:
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _ledger_update(path: str, fn) -> None:
    """Read-modify-write under a file lock (several watcher processes patrol concurrently without clobbering each other)."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            d = _ledger_load(path)
            fn(d)
            tmp = path + f".{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, path)
    except OSError:
        pass


def _targets(port: int, timeout: float = 10.0) -> list[dict]:
    """Browser-level Target.getTargets (with openerId: tabs popped up via window.open / target=_blank point to their
    opener, even for noopener links). Read-only."""
    v = json.load(_http(port, "/json/version", timeout=timeout))
    ws = WS("127.0.0.1", port, "/devtools" + v["webSocketDebuggerUrl"].split("/devtools", 1)[1], timeout)
    try:
        ws.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {}).get("targetInfos", [])
        raise CDPError("Target.getTargets timed out")
    finally:
        ws.close()


def _openers(port: int) -> dict[str, str] | None:
    """page targetId -> openerId; None if unreadable (never raises: cleanup must not blow up; callers then skip orphan collection)."""
    try:
        return {t["targetId"]: t["openerId"] for t in _targets(port)
                if t.get("type") == "page" and t.get("openerId")}
    except (OSError, ValueError, KeyError, IndexError, TypeError, CDPError):
        return None


def _open_blank(port: int) -> str | None:
    """Open a blank resident tab (not in the ledger, so the patrol treats it as the resident tab); None on failure."""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
        return json.load(urllib.request.urlopen(req, timeout=10)).get("id")
    except (OSError, ValueError):
        return None


def safe_url(u) -> str:
    """URL as written to logs / seen.json / alerts: strip userinfo and query (login callbacks carry code / token there);
    of the fragment keep only a hash-route path (`#/family/feed`), drop things like `#access_token=…`; cap at 120 chars."""
    from urllib.parse import urlsplit
    try:
        p = urlsplit(str(u))
    except ValueError:
        return ""
    host = p.netloc.rsplit("@", 1)[-1]
    m = re.match(r"/[\w\-./]*", p.fragment)
    frag = m.group(0) if m else ""
    base = f"{p.scheme}://{host}{p.path}" if host else (f"{p.scheme}:{p.path}" if p.scheme else p.path)
    out = base + (f"#{frag}" if frag else "")
    return out[:120]


def descendants(openers: dict[str, str], roots) -> set[str]:
    """Tabs popped up by roots (including grandchildren), excluding the roots themselves."""
    roots = set(roots)
    out: set[str] = set()
    frontier = set(roots)
    while frontier:
        nxt = {t for t, o in openers.items() if o in frontier and t not in out and t not in roots}
        out |= nxt
        frontier = nxt
    return out


def sweep(port: int, *, ttl: float = TAB_TTL_S, orphan_ttl: float = ORPHAN_TTL_S, limit: int = TAB_LIMIT,
          now=time.time, ledger: str | None = None) -> dict:
    """Fallback patrol (when a process is SIGKILLed / timed out, its finally never runs; this collects the leftovers).
    friday:9333 is Gideon's dedicated instance; nobody browses in it by hand:
    1. ledger tabs open longer than ttl (and their pop-ups) are closed; ledger entries whose tab is gone are removed;
    2. page tabs outside the ledger (pop-ups, tabs of killed processes) are closed once first seen > orphan_ttl ago,
       logging the URL first. Always keep 1 resident tab (the earliest-seen non-ledger tab) to keep the login alive:
       closing the last tab closes the browser window. If every tab is an expired ledger tab, a blank resident tab
       is opened first (or, failing that, one is kept and removed from the ledger).
       Pop-ups of still-live ledger tabs belong to them, not orphans; if openerId is unreadable, no orphans are
       collected this round (can't tell whose child a tab is).
    Exceeding limit only sets over_limit; the caller alerts."""
    path = ledger or ledger_path()
    pages = list_pages(port)
    live = {t["id"]: t for t in pages}
    led = _ledger_load(path)
    got = _openers(port)
    openers = got or {}
    t_now = now()
    plan: list[dict] = []       # to close: {id, task, why, age_s}
    gone: list[str] = []

    for tid, rec in led.items():
        age = t_now - float(rec.get("t", t_now))
        if tid not in live:
            gone.append(tid)
        elif age > ttl:
            plan += [{"id": k, "task": rec.get("task"), "why": "child", "age_s": int(age)}
                     for k in sorted(descendants(openers, {tid})) if k in live]
            plan.append({"id": tid, "task": rec.get("task"), "why": "ttl", "age_s": int(age)})

    planned = {c["id"] for c in plan}
    owned = {t for t in led if t in live and t not in planned}
    owned |= descendants(openers, owned)
    unknown = [t for t in live if t not in owned and t not in planned]
    seen_file = _seen_path(path)
    old = _ledger_load(seen_file)
    seen = {t: old[t] for t in unknown if isinstance(old.get(t), dict)}
    for t in unknown:
        seen.setdefault(t, {"t": t_now, "url": safe_url(live[t].get("url", ""))})
    if unknown and got is not None:
        resident = min(unknown, key=lambda t: (float(seen[t].get("t", t_now)), t))
        for t in unknown:
            age = t_now - float(seen[t].get("t", t_now))
            if t != resident and age > orphan_ttl:
                plan.append({"id": t, "task": None, "why": "orphan", "age_s": int(age)})
    if live and {c["id"] for c in plan} >= set(live):
        # everything would close -> open a blank resident tab first (don't keep an expired ledger tab: if its process is alive, its finally will close it); keep one only if that fails
        fresh = _open_blank(port)
        if fresh:
            seen[fresh] = {"t": t_now, "url": "about:blank"}
        else:
            keep = next((c for c in plan if c["why"] == "ttl"), plan[0])
            plan.remove(keep)
            gone.append(keep["id"])
            seen[keep["id"]] = {"t": t_now, "url": safe_url(live[keep["id"]].get("url", ""))}

    closed = []
    for c in plan:
        if close_tab(port, c["id"]):
            closed.append({**c, "url": safe_url(live[c["id"]].get("url", ""))})
            seen.pop(c["id"], None)
    gone += [c["id"] for c in closed if c["why"] == "ttl"]
    if gone:
        _ledger_update(path, lambda d: [d.pop(g, None) for g in gone])
    closed_ids = {c["id"] for c in closed}

    def _merge(d: dict) -> None:
        # concurrent patrols: keep the earlier first-seen time; never overwrite with our stale snapshot (would reset others' timers)
        cur = {k: v for k, v in d.items() if isinstance(v, dict) and k not in closed_ids and (k in live or k in seen)}
        for k, v in seen.items():
            if k not in cur or float(v.get("t", t_now)) < float(cur[k].get("t", t_now)):
                cur[k] = v
        d.clear()
        d.update(cur)
    _ledger_update(seen_file, _merge)

    done = {c["id"] for c in closed}
    left = [t for t in pages if t["id"] not in done]
    return {"closed": closed, "pages": len(left), "urls": [safe_url(t.get("url", ""))[:80] for t in left],
            "over_limit": len(left) > limit, "limit": limit}


def patrol(port: int, log=print, *, alert=None, **kw) -> dict:
    """Called at the start of each round: sweep, log tab count + URLs and what was closed, alert the owner when over the limit (system class service.silent; deduped 24h by the executor)."""
    rep = sweep(port, **kw)
    log(f"tabs: {rep['pages']} {rep['urls']}")
    if rep["closed"] or rep["over_limit"]:
        log(f"tab patrol: closed {[(c['why'], c.get('task'), c['url'], c['age_s']) for c in rep['closed']]}; "
            f"now {rep['pages']} (limit {rep['limit']})" + (" OVER LIMIT" if rep["over_limit"] else ""))
    if rep["over_limit"]:
        try:
            if alert is None:
                from gideon import notifyclient

                def alert(t, b):
                    return notifyclient.push_cli(t, b, "service.silent")
            alert("Too many tabs in friday ego", f"The dedicated ego instance on friday has {rep['pages']} page tabs, "
                  f"over the limit of {rep['limit']}. Tabs outside the ledger are closed after 30 minutes (1 is kept "
                  "to keep the login alive); staying over the limit means something keeps opening new tabs: "
                  + "; ".join(rep["urls"][:8]))
        except Exception as e:   # an alert failure must not break the watcher
            log(f"tab-limit alert not sent: {type(e).__name__}")
    return rep


_OPEN: dict[str, int] = {}          # tab_id -> port, atexit fallback (normal exit / SIGTERM via sys.exit)


def _atexit_close() -> None:
    for tid, port in list(_OPEN.items()):
        for kid in sorted(descendants(_openers(port) or {}, {tid})):
            close_tab(port, kid)
        close_tab(port, tid)
        _OPEN.pop(tid, None)


atexit.register(_atexit_close)


class Page:
    """Only owned_tab may construct this (tests/test_cdp_tab_gate.py scans call sites)."""

    def __init__(self, port: int, tab: dict, timeout: float = 30.0):
        self.port, self.timeout, self._id, self.tab_id = port, timeout, 0, tab["id"]
        self.events: list[dict] = []        # CDP events collected while call() reads frames (for Network.* capture)
        self.req_at: dict[str, float] = {}  # requestId → when the page sent it (wallTime of requestWillBeSent; not subject to the events cap)
        self.ws = WS("127.0.0.1", port, "/devtools/page/" + tab["id"], timeout)

    def call(self, method: str, **params):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            msg = json.loads(self.ws.recv())
            self._keep(msg)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CDPError(f"{method}: {msg['error']}")
                return msg.get("result", {})
        raise CDPError(f"{method} timed out")

    def _keep(self, msg: dict) -> None:
        """Keep the event; note separately when each request was sent (after opening a thread, "new responses sent after the click" are told by send time)."""
        if "method" not in msg:
            return
        if msg["method"] == "Network.requestWillBeSent":
            p = msg.get("params") or {}
            if isinstance(p.get("wallTime"), (int, float)) and p.get("requestId"):
                self.req_at.setdefault(p["requestId"], float(p["wallTime"]))   # a redirect reuses the requestId: only the first send counts
        if len(self.events) < 5000:
            self.events.append(msg)

    def evaluate(self, expr: str):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise CDPError("page script exception: " + str(r["exceptionDetails"].get("text")))
        return r.get("result", {}).get("value")

    def navigate(self, url: str, settle: float = 6.0) -> None:
        self.call("Page.navigate", url=url)
        time.sleep(settle)

    def click(self, selector_expr: str, *, wait_hit: float = 0.0, sleep=time.sleep, clock=time.monotonic) -> None:
        """Real mouse click: selector_expr is a JS expression returning the element; React controls often ignore a
        scripted .click(), so mouse events are dispatched.
        wait_hit > 0: after scrolling into view, wait (up to wait_hit seconds) until the element itself (or a descendant)
        is on top at the click point and has stayed there HIT_STABLE_S; otherwise CDPError (clicking anyway would hit
        something else). Klasso's conversation list is virtually scrolled and disables pointer-events while scrolling,
        so an immediate click lands on the list container. Coordinates are recomputed each poll (re-layout after scroll)."""
        r = self.evaluate(f"""(()=>{{const e={selector_expr}; if(!e) return null; e.scrollIntoView({{block:'center'}});
            const b=e.getBoundingClientRect(); return [b.x+b.width/2,b.y+b.height/2]}})()""")
        if not r:
            raise CDPError("click target not found: " + selector_expr[:80])
        if wait_hit > 0:
            deadline, since, last = clock() + wait_hit, None, None
            while True:
                h = self.evaluate(HIT_JS % selector_expr)
                if h is None:
                    raise CDPError("click target disappeared: " + selector_expr[:80])
                if h and h == last and since is not None and clock() - since >= HIT_STABLE_S:
                    r = h
                    break
                if not h or h != last:                   # not on top / coordinates changed (still scrolling): restart the stability timer
                    since = clock() if h else None
                last = h
                if clock() >= deadline:
                    raise CDPError(f"click target never stably on top at the click point within {wait_hit:g}s (still scrolling / covered): " + selector_expr[:80])
                sleep(HIT_POLL_S)
        for t in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=t, x=r[0], y=r[1], button="left", clickCount=1)

    # ---- read-only capture of the page's own API responses: only enables the Network domain and reads bodies; never sends or modifies requests
    def net_enable(self) -> None:
        self.call("Network.enable")

    def net_pump(self, seconds: float) -> None:
        """Idle for `seconds`, collecting arriving events into self.events (API responses from page loads / opening a conversation arrive here)."""
        end = time.monotonic() + seconds
        old = self.ws.sock.gettimeout()
        try:
            while time.monotonic() < end:
                self.ws.sock.settimeout(max(0.05, end - time.monotonic()))
                try:
                    msg = json.loads(self.ws.recv())
                except (socket.timeout, TimeoutError):
                    break
                self._keep(msg)
        finally:
            self.ws.sock.settimeout(old)

    def net_bodies(self, url_re, *, limit: int = 40) -> list[dict]:
        """Return [{"url","body"[,"sent"]}]: bodies of collected responses whose URL matches url_re (Network.getResponseBody, read-only). Already-fetched ones are skipped.
        sent = when the page sent the request (epoch seconds, same clock as the page's Date.now(); absent if requestWillBeSent was not captured)."""
        import re as _re
        pat = _re.compile(url_re)
        out = []
        finished = {ev.get("params", {}).get("requestId") for ev in self.events if ev.get("method") == "Network.loadingFinished"}
        failed = {ev.get("params", {}).get("requestId") for ev in self.events if ev.get("method") == "Network.loadingFailed"}
        for ev in list(self.events):
            if ev.get("method") != "Network.responseReceived":
                continue
            r = ev["params"].get("response", {})
            rid = ev["params"].get("requestId")
            if not pat.search(r.get("url", "")) or ev.get("_done"):
                continue
            try:
                b = self.call("Network.getResponseBody", requestId=rid)
            except CDPError:                    # body may not be complete / not yet available: retry next time (otherwise one failure would lose it forever)
                if rid in failed:
                    ev["_done"] = True
                elif rid in finished:           # count a try only after loading finished, at most BODY_TRIES; unfinished ones don't count (slow responses aren't given up early)
                    ev["_tries"] = ev.get("_tries", 0) + 1
                    ev["_done"] = ev["_tries"] >= BODY_TRIES
                continue
            ev["_done"] = True
            body = b.get("body", "")
            if b.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "replace")
            sent = getattr(self, "req_at", {}).get(rid)
            out.append({"url": r.get("url", ""), "body": body, **({"sent": sent} if sent is not None else {})})
            if len(out) >= limit:
                break
        return out

    def screenshot_png(self) -> bytes:
        return base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"])

    def close(self) -> None:
        self.ws.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def tunnel(ssh_host: str, remote_port: int = 9333, wait: float = 15.0):
    """ssh -L from a random local port to 127.0.0.1:remote_port on ssh_host; torn down on exit."""
    port = free_port()
    p = subprocess.Popen(["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes",
                          "-o", "ConnectTimeout=10", "-L", f"127.0.0.1:{port}:127.0.0.1:{remote_port}", ssh_host],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if p.poll() is not None:
                raise CDPError("ssh tunnel failed to start: " + (p.stderr.read().decode(errors="replace")[:200] if p.stderr else ""))
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.3)
        else:
            raise CDPError("ssh tunnel timed out")
        yield port
    finally:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


@contextmanager
def owned_tab(port: int, url: str, *, task: str = "unknown", timeout: float = 30.0, ledger: str | None = None):
    """The only entry point: PUT /json/new opens our own tab -> yield Page -> finally always closes it (exception /
    timeout / atexit), together with its pop-ups (by openerId).
    The login lives in browser cookies, so closing tabs does not log out. Never reuses someone else's tab."""
    path = ledger or ledger_path()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{quote(url, safe=':/?&=%#')}", method="PUT")
    tab = json.load(urllib.request.urlopen(req, timeout=timeout))
    tid = tab["id"]
    _OPEN[tid] = port
    _ledger_update(path, lambda d: d.__setitem__(tid, {"t": time.time(), "task": task, "pid": os.getpid()}))
    pg = None
    try:
        pg = Page(port, tab, timeout)
        yield pg
    finally:
        if pg is not None:
            pg.close()
        for kid in sorted(descendants(_openers(port) or {}, {tid})):   # also close pop-ups (conversation / attachment target=_blank)
            close_tab(port, kid)
        close_tab(port, tid)
        _OPEN.pop(tid, None)
        _ledger_update(path, lambda d: d.pop(tid, None))
