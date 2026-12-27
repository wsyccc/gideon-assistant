# -*- coding: utf-8 -*-
"""Unified public MCP entry point: pure-function core `Gateway.handle(Req) -> Resp` (called directly by tests) + a thin http.server shell. Design doc docs/design/public-mcp.md.
Layers (don't reorder): kill switch → IP rate limit → path allow-list → Origin → size → routing; /mcp then: Bearer → token rate limit → profile → tool allow-list → strict validation → executor.
Unauthorized responses carry no tool list / version / internals; every rejection is audited.
Alert titles / bodies (Alerter.alert calls) are Lark cards read by the owner in the plain-language three-part format — Chinese by design."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import queue
import re
import secrets
import time
import threading
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from ..timeutil import home_tz
from . import tokshape
from . import tools as T
from .confirm import task_id_for
from .state import PW_FILE, RateLimiter, State, check_password, write_private

CONFIG = Path(__file__).resolve().parents[3] / "config" / "mcp_gateway.toml"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
OAUTH_PATHS = {"/oauth/register", "/oauth/authorize", "/oauth/token", "/oauth/revoke", "/oauth/resource"}
WELLKNOWN_AS = ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp")
WELLKNOWN_PR = ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp")
CLI = "bin/gideon-mcp"            # command prefix the owner copies from alerts (⛔ never a nonexistent subcommand)
IDLE_CLIENT_TTL = 86400           # clients registered 24 h ago that still have no token / code are purged at the next registration (keeps max_clients from filling up)
CONFIRM_DEDUP_TTL = 30 * 86400  # no second card while a confirmation with the same content and authorization has no result (send cards never expire, so remember long; released once resolved)
OPEN_STATES = ("waiting_for_confirmation", "running", "unknown")
RID_WINDOW = 120                  # write-tool request_id dedup window (seconds, from first sight, not renewed): same request inside = retry, reuse rid; outside = new call
PROBE_HEADER = "x-gideon-probe"   # header for our own probe credential (see State.issue_probe; ⛔ never in audit / logs)
PROBE_PER_MIN = 120               # per-minute request cap per probe session (per session, no crowding; outside IP rate limits and alerts; the credential exists only on server, this is a backstop)
PROBE_REGISTER_PER_HOUR = 20      # registration cap per probe session (per session; doesn't use the global register_per_hour or crowd each other)
MAX_CONCURRENT = 32               # max connections held by the http shell (checked on accept, excess closed immediately; slow headers can't exhaust threads)
_NAME_BAD = re.compile(r"[^\w .()\-]")


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(Path(path).read_text("utf-8"))


def config_problems(cfg: dict, reg=None) -> list[str]:
    """Static self-check before starting: any problem → refuse to start."""
    p = []
    bind = (cfg.get("server", {}).get("bind") or "").strip()
    if bind in ("", "0.0.0.0", "::", "*"):
        p.append(f"bind={bind!r}: must be a specific LAN address (the MCP service listens only on the LAN)")
    for name, prof in (cfg.get("profile") or {}).items():
        for t in prof.get("tools", []):
            if t not in T.TOOLS:
                p.append(f"tool {t} in profile.{name} is not defined")
                continue
            cap = T.TOOLS[t]["cap"]
            c = reg.capability(cap) if reg is not None else None
            why = T.blocked(t, getattr(c, "kind", None))
            if why:
                p.append(f"tool {t} in profile.{name}: {why}")
            if T.TOOLS[t].get("owner_only") and name != T.OWNER_PROFILE:
                p.append(f"tool {t} in profile.{name} may only be given to the owner profile ({T.OWNER_PROFILE})")
            if reg is not None and c is None:
                p.append(f"capability {cap} referenced by tool {t} is not registered in capabilities.toml")
    return p


@dataclass
class Req:
    method: str
    path: str
    headers: dict = field(default_factory=dict)   # lower-case keys
    body: bytes = b""
    peer: str = ""
    n_auth: int = 0   # number of Authorization headers (counted by the http shell; headers keeps only the last), only for bad_token diagnostics


@dataclass
class Resp:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)


def _json(status: int, obj, headers: dict | None = None) -> Resp:
    return Resp(status, json.dumps(obj, ensure_ascii=False).encode(), {"Content-Type": "application/json", **(headers or {})})


_CSP_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


def csp_origin(uri: str) -> str | None:
    """Origin (https://host[:port]) of a redirect_uri, for CSP form-action and registration checks; host only accepts [a-z0-9.-] (IDNs must be registered in xn-- form);
    any character that could be spliced into CSP syntax (; , whitespace ' * etc.) → unjudgeable → None."""
    try:
        u = urlsplit(uri)
        port = u.port
    except ValueError:
        return None
    host = (u.hostname or "").lower()   # no own IDNA conversion (Python's IDNA 2003 differs from browsers' UTS46, e.g. faß.de); valid_redirect rejects at registration
    if u.scheme != "https" or not _CSP_HOST.fullmatch(host):
        return None
    return f"https://{host}" + (f":{port}" if port is not None else "")


def _page(status: int, title: str, inner: str, form_to: str | None = None) -> Resp:
    """form_to = the registered redirect_uri this page's form 302s to after submit: Chrome also applies form-action to redirects after a form submit,
    so 'self' alone would block the jump back to the client callback; only this one origin is allowed, no wildcards."""
    doc = f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>{html.escape(title)}</title>{inner}"
    o = csp_origin(form_to) if form_to else None
    fa = "'self'" + (f" {o}" if o else "")
    return Resp(status, doc.encode(), {"Content-Type": "text/html; charset=utf-8",
                                       "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; form-action {fa}; frame-ancestors 'none'"})


def valid_redirect(uri: str) -> bool:
    """https public domains only; no http / custom schemes / IP literals / localhost / credentials / fragments / path traversal."""
    if not isinstance(uri, str) or len(uri) > 300 or any(ord(c) < 33 for c in uri):
        return False
    u = urlsplit(uri)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password or u.fragment:
        return False
    if host == "localhost" or host.endswith((".local", ".internal", ".lan", ".home.arpa")) or "." not in host:
        return False
    if all(c.isdigit() or c == "." for c in host) or ":" in host:   # IPv4 / IPv6 literals
        return False
    if not host.rsplit(".", 1)[-1].isalpha():   # last label must be an alphabetic TLD (blocks hex / octal forms like 0x7f.0.0.1)
        return False
    if csp_origin(uri) is None:   # origins that can't form a CSP source (non-ASCII / underscores…) are rejected at registration, otherwise the authorize page's form-action blocks and Allow hangs
        return False
    return ".." not in u.path


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not (43 <= len(verifier) <= 128):
        return False
    d = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(d, challenge)


def _alert_name(name: str) -> str:
    """The app's self-reported name in alert titles: strip characters that look like technical identifiers (underscore / slash / dot / backtick…), keeping letters, digits, spaces and Chinese."""
    return " ".join(re.sub(r"[^0-9A-Za-z\u4e00-\u9fff \-]", " ", name).split())[:30] or "未命名应用"


class AlertJournalError(RuntimeError):
    """The alert journal can't be written: the caller should skip any step that is only safe after recording (e.g. switching to push)."""


class Alerter:
    """Tells the owner about anomalies (one card from the system bot): same kind at most once per 10 min; ⛔ request threads only enqueue, sending happens on a background thread
    (synchronous sending once made /oauth/register take 37–44 s to return 201, timing out connector setup in Grok). Send failures / a full queue never affect requests.

    Bodies are written by code in the plain three parts (conclusion = title / what happened / what you need to do, commands and ids in a trailing "details"), never rewritten by a model;
    ⛔ no "this is not a fault" when nothing is wrong (owner preference); expected events say in one sentence who it is and whether action is needed.

    Delivery ledger (write before send): each alert is written to the journal (pending_file, 600) with a fixed rid on enqueue and removed once sent; failures retry in-process per RETRY_S,
    and after the process exits the next start's `replay` continues, MAX_TRIES in total. The journal belongs to **one** process: replay first takes an exclusive file lock next to it
    (flock, held for the process lifetime), and nothing is written or sent before that; serve takes over before opening the door — on restart the new process waits until the old one (including its exit drain) is fully gone. Channel choice and no-resend logic are up to send (see cli._alert_send):
    Alerter only hands it this alert's channel state; send records via mark(**fields) before acting — if mark can't write it raises AlertJournalError."""
    QUEUE_MAX = 100        # live enqueue cap (replays aren't capped; everything in the journal must be sent)
    MAX_TRIES = 3
    RETRY_S = (60.0, 300.0)

    def __init__(self, send, now=time.time, cooldown: float = 600.0, *, background: bool = True,
                 pending_file: Path | None = None, retry_s: tuple = RETRY_S):
        """send(title, body, rid, state=, mark=): rid is always the same for one alert (retries / replays too); returns on success, raises on failure."""
        self.send, self.now, self.cooldown, self.last = send, now, cooldown, {}
        self.background, self.pending_file, self.retry_s = background, pending_file, tuple(retry_s)
        self._q: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._journal: dict[str, dict] = {}              # rid → {t, b, tries, s: channel state} (kept in sync with pending_file)
        self._owner = threading.Event()                  # write / send only after taking the journal lock (no journal file = exclusive by nature)
        self._lock_fd: int | None = None
        if pending_file is None:
            self._owner.set()

    @staticmethod
    def text(title: str, happened: str, todo: str, detail: str = "") -> str:
        out = f"结论:{title}\n发生了什么:{happened}\n要你做什么:{todo}"
        return out + (f"\n细节:{detail}" if detail else "")

    def __call__(self, key: str, title: str, happened: str, todo: str, detail: str = "") -> None:
        rid = secrets.token_hex(8)
        item = (f"[MCP 入口] {title}", self.text(title, happened, todo, detail), rid)
        with self._lock:
            t = self.now()
            if t - self.last.get(key, -1e12) < self.cooldown:
                return
            if self.background and self._q.qsize() >= self.QUEUE_MAX:   # sender stuck and backlogged: drop this one, ⛔ no cooldown recorded, don't delay the request
                return
            self._journal[rid] = {"t": item[0], "b": item[1], "tries": 0, "s": {}}
            self._save(strict=False)        # failing to write only loses restart replay; the alert is still sent
            self.last[key] = t
            if self.background:
                self._q.put_nowait(item)
                self._ensure_worker()
        if not self.background:
            self._send(item)

    # ———— Ledger ————
    def _save(self, strict: bool) -> None:
        """Call with self._lock held. strict: raise AlertJournalError if it can't write. Before taking over the journal (lock not held) only memory is updated; merged on takeover."""
        if self.pending_file is None:
            return
        if not self._owner.is_set():
            if strict:
                raise AlertJournalError("alert journal not taken over yet")
            return
        try:
            if self._journal:
                write_private(self.pending_file, json.dumps(self._journal, ensure_ascii=False))
            else:
                self.pending_file.unlink(missing_ok=True)
        except OSError as e:
            import sys
            print(f"gideon-mcp: cannot write alert journal {type(e).__name__}", file=sys.stderr)
            if strict:
                raise AlertJournalError(type(e).__name__) from None

    def _mark(self, rid: str, **fields) -> None:
        """Persist before counting: if it can't write, restore memory too and raise (otherwise a retry would assume it was recorded)."""
        with self._lock:
            e = self._journal.get(rid)
            if e is None:
                return
            self._journal[rid] = {**e, "s": {**e["s"], **fields}}
            try:
                self._save(strict=True)
            except AlertJournalError:
                self._journal[rid] = e
                raise

    def _settle(self, rid: str, ok: bool) -> float | None:
        """Sent → removed from the journal; failed → tries +1 and kept, → seconds until the in-process retry (None = no more retries: done / gave up at max tries)."""
        with self._lock:
            e = self._journal.get(rid)
            if e is None:
                return None
            e["tries"] = int(e.get("tries") or 0) + 1
            done = ok or e["tries"] >= self.MAX_TRIES
            if done:
                self._journal.pop(rid)
                if not ok:
                    import sys
                    print(f"gideon-mcp: alert not sent after {e['tries']} tries, giving up: {e['t'][:60]}", file=sys.stderr)
            self._save(strict=False)
            return None if done else self.retry_s[min(e["tries"], len(self.retry_s)) - 1]

    def replay(self) -> int:
        """Take over the alert journal: take the exclusive file lock first (waits while the old process is alive), then resend alerts that failed last time
        (original rid, channel state and tries; not subject to cooldown) → count. serve calls it before opening the door (binding the port)."""
        if self.pending_file is None:
            return 0
        import fcntl
        self.pending_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.pending_file) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self._lock_fd = fd
        try:
            d = json.loads(self.pending_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError) as e:   # unreadable / corrupt: ⛔ don't overwrite as an empty journal (would lose pending replays); move it aside as evidence
            import sys
            d = {}
            bad = self.pending_file.with_name(f"{self.pending_file.name}.bad-{int(time.time())}")
            try:
                os.replace(self.pending_file, bad)
                print(f"gideon-mcp: alert journal unreadable ({type(e).__name__}); moved to {bad.name} for a human to inspect", file=sys.stderr)
            except OSError:
                print(f"gideon-mcp: alert journal unreadable and can't be moved ({type(e).__name__}); this process won't write it (alerts still sent)", file=sys.stderr)
                self.pending_file = None
        ents = {str(k): v for k, v in (d.items() if isinstance(d, dict) else [])
                if isinstance(v, dict) and isinstance(v.get("t"), str) and isinstance(v.get("b"), str)}
        items = [(v["t"], v["b"], k) for k, v in ents.items()]
        with self._lock:
            for k, v in ents.items():
                self._journal[k] = {"t": v["t"], "b": v["b"], "tries": int(v.get("tries") or 0),
                                    "s": dict(v["s"]) if isinstance(v.get("s"), dict) else {}}
            self._owner.set()
            self._save(strict=False)        # merge: alerts received only in memory before takeover (right after start) are persisted too
            if self.background:
                for it in items:
                    self._q.put_nowait(it)
                if items:
                    self._ensure_worker()
        if not self.background:
            for it in items:
                self._send(it)
        return len(items)

    # ———— Sending ————
    def _ensure_worker(self) -> None:
        """Call with self._lock held."""
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name="mcpgw-alert", daemon=True)
            self._worker.start()

    def _requeue(self, item) -> None:
        with self._lock:
            if item[2] in self._journal:
                self._q.put_nowait(item)
                self._ensure_worker()

    def _send(self, item) -> None:
        rid = item[2]
        with self._lock:
            state = dict((self._journal.get(rid) or {}).get("s") or {})
        try:
            self.send(*item, state=state, mark=lambda **f: self._mark(rid, **f))
            ok = True
        except Exception:  # notification failures must not take down the gateway
            ok = False
        delay = self._settle(rid, ok)
        if delay is not None and self.background:
            tm = threading.Timer(delay, self._requeue, args=(item,))
            tm.daemon = True
            tm.start()

    def close(self) -> None:
        """Release the journal lock (the OS also releases it on exit; used in tests to simulate "the old process exited")."""
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
            self._owner.clear()

    def _run(self) -> None:
        self._owner.wait()                  # don't send before taking over the journal: the old process may still be sending the same batch
        while True:
            item = self._q.get()
            try:
                self._send(item)
            finally:
                self._q.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for the queue to drain (tests / before exit) → whether it drained."""
        end = time.monotonic() + timeout
        while self._q.unfinished_tasks:
            if time.monotonic() > end:
                return False
            time.sleep(0.01)
        return True


class Gateway:
    def __init__(self, cfg: dict, state: State, reg, execute, alert, *, now=time.time, pw_file: Path = PW_FILE):
        """execute(cap_id, params, profile, request_id) -> {"status", "message", "result"}; reg = capability registry."""
        self.cfg, self.st, self.reg, self.execute, self.alert, self.now, self.pw_file = cfg, state, reg, execute, alert, now, pw_file
        self.lim = RateLimiter(now)
        self.csrf_key = secrets.token_bytes(32)
        s = cfg["server"]
        self.base = s["public_base"].rstrip("/")
        self.trusted = set(s.get("trusted_proxies", []))
        self.max_body = int(s.get("max_body", 32768))
        u = urlsplit(self.base)
        self.origins = set(s.get("allowed_origins", [])) | {f"{u.scheme}://{u.netloc}"}   # browsers send their own Origin on the authorize page's form POST
        self.L, self.ttl = cfg["limits"], cfg["ttl"]
        self._rids, self._rid_lock = {}, threading.Lock()   # canonical request → (rid, last time)
        self._confirm_lock, self._confirming = threading.Lock(), set()   # content keys with a card being sent (never two concurrently for the same thing)
        self._busy, self._busy_lock = 0, threading.Lock()   # in-flight request count (for the exit drain)
        self._tl = threading.local()   # this request's probe marker (reset on each entry to _handle; the http shell handles one request per thread)

    # ———— Entry ————
    def busy(self, d: int) -> None:
        with self._busy_lock:
            self._busy += d

    def handle(self, r: Req) -> Resp:
        self.busy(+1)
        try:
            return self._handle(r)
        finally:
            self.busy(-1)

    def drain(self, timeout: float) -> bool:
        """Before exit (best effort; anything unsent is in the alert journal and replayed at next start): first wait for in-flight connections / requests (including accepted ones still reading headers; idle keep-alive connections time out reading within 10 s), which may still produce alerts, then wait for background alerts to finish → whether all done."""
        end = time.monotonic() + timeout
        while self._busy and time.monotonic() < end:
            time.sleep(0.01)
        flush = getattr(self.alert, "flush", None)
        return (not self._busy) and (flush(max(0.0, end - time.monotonic())) if flush else True)

    def _handle(self, r: Req) -> Resp:
        ip = self._ip(r)
        self._tl.probe = self._probe_of(r)
        if self.st.killed():
            if self.lim.allow("kill-audit", 6):
                self._audit(ev="killed_request", ip=ip, path=r.path[:80])
            return _json(403, {"error": "closed"})
        if self._probing():   # our own probe: separate rate limit, outside IP counts, no alerts
            if not self.lim.allow(f"probe:{self._tl.probe}", PROBE_PER_MIN):
                self._audit(ev="rate_limited", scope="probe", ip=ip)
                return _json(429, {"error": "rate_limited"}, {"Retry-After": "60"})
        elif not self.lim.allow(f"ip:{ip}", int(self.L["ip_per_min"])):
            self._audit(ev="rate_limited", scope="ip", ip=ip)
            self.alert("rate-ip", "有个地址请求太频繁,已被暂时挡住", "同一个来源一分钟内请求超过上限,超出的都被拒了;正常连接不受影响。",
                       "偶尔一次不用你做;反复出现再看审计记录。", "群晖审计日志里 rate_limited 那几行")
            return _json(429, {"error": "rate_limited"}, {"Retry-After": "60"})
        path = r.path.split("?", 1)[0]
        query = r.path.split("?", 1)[1] if "?" in r.path else ""
        if not self._path_ok(path):
            return self._deny(ip, 404, "not_found", path)
        if len(r.body) > self.max_body:
            self._audit(ev="body_too_large", ip=ip, size=len(r.body))
            return _json(413, {"error": "too_large"})
        org = r.headers.get("origin")
        if org and org not in self.origins:
            return self._deny(ip, 403, "forbidden_origin", path)
        try:
            if path in WELLKNOWN_AS:
                return self._as_meta()
            if path in WELLKNOWN_PR or path == "/oauth/resource":
                return _json(200, {"resource": self.base + "/mcp", "authorization_servers": [self.base]})
            if path == "/oauth/register":
                return self._register(r, ip)
            if path == "/oauth/authorize":
                return self._authorize(r, ip, query)
            if path == "/oauth/token":
                return self._token(r, ip)
            if path == "/oauth/revoke":
                return self._revoke(r)
            return self._mcp(r, ip)
        except Exception as e:  # any internal error returns only a generic 500, no leaks
            self._audit(ev="internal_error", ip=ip, path=path, err=type(e).__name__)
            return _json(500, {"error": "server_error"})

    # ———— Our own probes ————
    def _probe_of(self, r: Req) -> str | None:
        """→ probe session id (valid credential) | "" (credential present but invalid / expired: counted and alerted like a normal request) | None (absent)."""
        tok = r.headers.get(PROBE_HEADER, "").strip()
        if not tok:
            return None
        return self.st.probe_id(tok[:200]) or ""

    def _probing(self) -> bool:
        return bool(getattr(self._tl, "probe", None))

    def _audit(self, **ev) -> None:
        """One audit line; requests with a probe credential get probe=True (invalid credential → probe="invalid"). ⛔ The credential itself is never audited."""
        p = getattr(self._tl, "probe", None)
        if p is not None:
            ev["probe"] = True if p else "invalid"
        self.st.audit(**ev)

    def _ip(self, r: Req) -> str:
        ip = r.peer
        if r.peer in self.trusted:
            xff = [x.strip() for x in r.headers.get("x-forwarded-for", "").split(",") if x.strip()]
            if xff:
                ip = xff[-1][:45]
        return self.bucket(ip)

    @staticmethod
    def bucket(ip: str) -> str:
        """Key for rate limiting / lockout: IPv6 bucketed by /64 (an attacker can rotate within a /64, so per-/128 counting would be no limit), IPv4 as is."""
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if a.version == 4:
            return str(a)
        if a.ipv4_mapped is not None:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))

    @staticmethod
    def _path_ok(path: str) -> bool:
        if path in OAUTH_PATHS or path == "/mcp" or path in WELLKNOWN_AS or path in WELLKNOWN_PR:
            return True
        return False   # anything with .. / %2e / // / any other path: everything but an exact match is a 404

    def _deny(self, ip: str, status: int, err: str, path: str) -> Resp:
        self._audit(ev="denied", ip=ip, status=status, reason=err, path=path[:80])
        self._count_unauth()
        return _json(status, {"error": err})

    def _count_unauth(self) -> None:
        if self._probing():   # deliberate failing requests from our own probe aren't scans (the audit has the probe marker)
            return
        n = int(self.L["unauth_alert_per_5min"])
        self.lim.allow("unauth", n, 300)            # stores only up to the threshold (a flood can't grow the list)
        if self.lim.count("unauth", 300) >= n:
            self.alert("unauth-burst", "有人在反复试着连公网入口,都被拒了", f"5 分钟内没带有效授权的请求被拒了 {n} 次以上,可能有人在扫这个入口。",
                       "持续出现就点下面的按钮关掉入口。", f"`{CLI} kill`")

    # ———— OAuth ————
    def _as_meta(self) -> Resp:
        b = self.base
        return _json(200, {
            "issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
            "registration_endpoint": b + "/oauth/register", "revocation_endpoint": b + "/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"]})

    def _register(self, r: Req, ip: str) -> Resp:
        if r.method != "POST":
            return _json(405, {"error": "method_not_allowed"})
        probe = getattr(self._tl, "probe", None) or None
        if probe:   # our own probe: separate quota, doesn't use the global one, no alert when exceeded; registered clients carry the session id and are deleted by end_probe afterwards
            if not self.lim.allow(f"register-probe:{probe}", PROBE_REGISTER_PER_HOUR, 3600):
                self._audit(ev="register_limited", ip=ip)
                return _json(429, {"error": "rate_limited"})
        elif not self.lim.allow("register", int(self.L["register_per_hour"]), 3600):
            self._audit(ev="register_limited", ip=ip)
            self.alert("register-limit", "新应用申请接入太多,已暂停受理", "一小时内来申请接入的应用超过上限,之后的申请都被拒了,疑似有人在刷。",
                       "不是你自己在反复添加连接器的话,点下面的按钮关掉入口。")
            return _json(429, {"error": "rate_limited"})
        if len(self.st.d["clients"]) >= int(self.L["max_clients"]):
            self.st.gc_idle_clients(IDLE_CLIENT_TTL)
        if len(self.st.d["clients"]) >= int(self.L["max_clients"]):
            return _json(400, {"error": "invalid_client_metadata", "error_description": "client limit reached"})
        try:
            m = json.loads(r.body or b"{}")
            assert isinstance(m, dict)
        except (ValueError, AssertionError):
            return _json(400, {"error": "invalid_client_metadata"})
        uris = m.get("redirect_uris")
        if not isinstance(uris, list) or not (1 <= len(uris) <= 3) or not all(valid_redirect(u) for u in uris):
            return _json(400, {"error": "invalid_redirect_uri"})
        if m.get("token_endpoint_auth_method", "none") != "none":
            return _json(400, {"error": "invalid_client_metadata", "error_description": "public clients only (PKCE)"})
        name = _NAME_BAD.sub("?", str(m.get("client_name") or "unnamed"))[:60] or "unnamed"   # goes into alerts / terminals: strip control characters and escape sequences
        c = self.st.add_client(name, uris, probe=probe)
        if c is None:   # the probe session ended after validation but before persisting: leave no orphan client
            self._audit(ev="register_probe_ended", ip=ip)
            return _json(400, {"error": "invalid_client_metadata"})
        self._audit(ev="client_registered", ip=ip, client=c["id"], name=name, hosts=[urlsplit(u).hostname for u in uris])
        if not probe:
            self.alert(f"newclient-{c['id']}", f"「{_alert_name(name)}」申请接入 Gideon 公网入口", "它现在还没有任何权限,要你在授权页输口令、选好档位才会放行。",
                       "是你刚在 Grok / Muse 里添加连接器就照常授权;不认识就别授权,用细节里的命令删掉它。",
                       f"回调 {urlsplit(uris[0]).hostname};`{CLI} revoke --client {c['id']}`")
        return _json(201, {"client_id": c["id"], "client_name": name, "redirect_uris": uris, "token_endpoint_auth_method": "none",
                           "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})

    def _csrf(self, cid: str, redirect: str, challenge: str, state: str) -> str:
        return hmac.new(self.csrf_key, "\0".join((cid, redirect, challenge, state)).encode(), "sha256").hexdigest()

    def _authorize(self, r: Req, ip: str, query: str) -> Resp:
        if r.method == "GET":
            q = {k: v[0] for k, v in parse_qs(query).items()}
        elif r.method == "POST":
            q = {k: v[0] for k, v in parse_qs(r.body.decode("utf-8", "replace")).items()}
        else:
            return _json(405, {"error": "method_not_allowed"})
        c = self.st.client(q.get("client_id", ""))
        ru, ch, stt = q.get("redirect_uri", ""), q.get("code_challenge", ""), q.get("state", "")[:200]
        if not c or ru not in c["redirect_uris"]:
            return _page(400, "error", "<p>Invalid client or redirect_uri.</p>")   # never redirect to an unverified address
        if q.get("response_type", "code") != "code" or q.get("code_challenge_method") != "S256" or not (43 <= len(ch) <= 128):
            return _page(400, "error", "<p>Invalid request (response_type=code and S256 PKCE required).</p>")   # not an open redirect
        if not self.pw_file.exists():
            return _page(503, "not configured", "<p>Not configured.</p>")
        tok = self._csrf(c["id"], ru, ch, stt)
        if r.method == "GET":
            opts = "".join(f"<option value='{html.escape(k)}'>{html.escape(v.get('title', k))}</option>" for k, v in self.cfg["profile"].items())
            hid = "".join(f"<input type=hidden name={k} value='{html.escape(v, quote=True)}'>" for k, v in
                          (("client_id", c["id"]), ("redirect_uri", ru), ("code_challenge", ch), ("code_challenge_method", "S256"), ("state", stt), ("csrf", tok)))
            return _page(200, "Authorize", f"<h3>Gideon: authorize client</h3><p>Name (self-declared, unverified): <b>{html.escape(c['name'])}</b><br>"
                         f"Will redirect to: <b>{html.escape(urlsplit(ru).hostname or '')}</b></p><form method=post>{hid}"
                         f"<label>Profile <select name=profile>{opts}</select></label><br><br><input type=password name=password autocomplete=off placeholder='passphrase'><br><br>"
                         f"<button name=decision value=allow>Allow</button> <button name=decision value=deny>Deny</button></form>", form_to=ru)
        # POST
        if not hmac.compare_digest(q.get("csrf", ""), tok):
            return self._deny(ip, 403, "bad_csrf", "/oauth/authorize")
        if q.get("decision") != "allow":
            return self._redir(ru, {"error": "access_denied", "state": stt})
        # Take a failure slot first (atomically) and give it back if the passphrase is right: concurrent POSTs can't slip into scrypt before the count increases
        lim1, k1, k2 = int(self.L["login_fail_per_10min"]), f"loginfail:{ip}", "loginfail:*"
        got1 = self.lim.reserve(k1, lim1, 600)
        got2 = self.lim.reserve(k2, 4 * lim1, 600) if got1 is not None else None
        if got1 is None or got2 is None:
            if got1 is not None:
                self.lim.undo(k1, got1)
            self._audit(ev="login_locked", ip=ip)
            self.alert("login-lock", "授权页口令被连续输错,已锁 10 分钟", "授权页口令连续输错到上限,10 分钟内不再受理,之后自动解开。",
                       "是你自己输错就等 10 分钟再试;不是你,点下面的按钮关掉入口。", f"`{CLI} kill`")
            return _json(429, {"error": "locked"})
        prof = q.get("profile", "")
        stored = self.pw_file.read_text("utf-8")
        if prof not in self.cfg["profile"] or not check_password(q.get("password", ""), stored):
            self._audit(ev="login_failed", ip=ip, client=c["id"])
            self._count_unauth()
            return _page(403, "denied", "<p>Denied.</p>")
        self.lim.undo(k1, got1)
        self.lim.undo(k2, got2)
        code = self.st.add_code(client=c["id"], profile=prof, challenge=ch, redirect_uri=ru, ttl=int(self.ttl["code"]))
        self._audit(ev="authorized", ip=ip, client=c["id"], profile=prof)
        return self._redir(ru, {"code": code, "state": stt})

    @staticmethod
    def _redir(uri: str, params: dict) -> Resp:
        sep = "&" if "?" in uri else "?"
        return Resp(302, b"", {"Location": uri + sep + urlencode({k: v for k, v in params.items() if v != ""}), "Cache-Control": "no-store"})

    def _token(self, r: Req, ip: str) -> Resp:
        if r.method != "POST":
            return _json(405, {"error": "method_not_allowed"})
        q = {k: v[0] for k, v in parse_qs(r.body.decode("utf-8", "replace")).items()}
        gt, cid = q.get("grant_type"), q.get("client_id", "")
        h = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        c = self.st.client(cid)
        if not c:
            self._audit(ev="token_bad_client", ip=ip)
            self._count_unauth()
            return _json(401, {"error": "invalid_client"}, h)
        ttl_a, ttl_r = int(self.ttl["access"]), int(self.ttl["refresh"])
        if gt == "authorization_code":
            ver = q.get("code_verifier", "")
            out, rec = self.st.redeem_code(q.get("code", ""), cid, q.get("redirect_uri"), lambda ch: pkce_ok(ver, ch),
                                           access_ttl=ttl_a, refresh_ttl=ttl_r)
            if not out:
                self._audit(ev="token_bad_code", ip=ip, client=cid)
                self._count_unauth()
                return _json(400, {"error": "invalid_grant"}, h)
            self._audit(ev="token_issued", ip=ip, client=cid, profile=rec["profile"])
            return _json(200, out, h)
        if gt == "refresh_token":
            out, rec, why = self.st.rotate_refresh(q.get("refresh_token", ""), cid, access_ttl=ttl_a, refresh_ttl=ttl_r)
            if not out:
                self._audit(ev="refresh_rejected", ip=ip, client=cid, why=why)
                if why == "replay":
                    self.alert(f"replay-{cid}", "有个已授权应用的旧凭证被重复使用,已收回它的授权", "这通常说明凭证可能泄露了,所以它这次授权整个作废,要重新授权才能用。",
                               "是 Grok / Muse 突然连不上就重新授权一次;反复出现点下面的按钮关掉入口。", f"客户端 {cid}")
                self._count_unauth()
                return _json(400, {"error": "invalid_grant"}, h)
            self._audit(ev="token_refreshed", ip=ip, client=cid, profile=rec["profile"])
            return _json(200, out, h)
        return _json(400, {"error": "unsupported_grant_type"}, h)

    def _revoke(self, r: Req) -> Resp:
        q = {k: v[0] for k, v in parse_qs(r.body.decode("utf-8", "replace")).items()}
        if q.get("token"):
            self.st.revoke_token(q["token"])
        return Resp(200, b"", {"Cache-Control": "no-store"})

    # ———— /mcp ————
    def _unauth(self, ip: str, why: str, shape: dict | None = None) -> Resp:
        self._audit(ev="unauthorized", ip=ip, why=why, **({"shape": shape} if shape else {}))
        self._count_unauth()
        return _json(401, {"error": "unauthorized"}, {"WWW-Authenticate": f'Bearer resource_metadata="{self.base}/oauth/resource"'})

    def _mcp(self, r: Req, ip: str) -> Resp:
        auth = r.headers.get("authorization", "")
        tok = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        rec = self.st.lookup(tok, "access") if tok else None
        if not rec:   # shape diagnostics: length / prefix class / quotes / whitespace / duplicate Bearer, ⛔ never the value
            shp = tokshape.shape(auth, r.headers, r.n_auth)
            if auth.strip():
                diag = self.st.diagnose(tok or tokshape.token_part(auth)[1], tokshape.clean(tokshape.token_part(auth)[1]))
                if diag:
                    shp["match"] = diag
            return self._unauth(ip, "no_token" if not tok else "bad_token", shp)
        if r.method != "POST":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "POST"})
        if not self.lim.allow(f"tok:{rec['family']}", int(self.L["token_per_min"])):
            self._audit(ev="rate_limited", scope="token", client=rec["client"], ip=ip)
            self.alert(f"rate-tok-{rec['client']}", "有个已授权应用调用太频繁,已被暂时挡住", "它一分钟内调用超过上限,超出的被拒了,过一分钟自动恢复。",
                       "偶尔一次不用你做;反复出现再看它在干什么。", f"客户端 {rec['client']}(档 {rec['profile']})")
            return _json(429, {"error": "rate_limited"}, {"Retry-After": "60"})
        if rec.get("key"):   # every use of a long-lived key is traced; ⛔ never the key itself
            self._audit(ev="key_used", client=rec["client"], profile=rec["profile"], ip=ip)
        try:
            msg = json.loads(r.body)
        except ValueError:
            return _json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:   # notification
            return Resp(202)
        if not isinstance(mid, (int, str)) or isinstance(mid, bool) or not isinstance(params, dict):
            return _json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        prof = rec["profile"]
        ok = lambda res: _json(200, {"jsonrpc": "2.0", "id": mid, "result": res})
        err = lambda code, m: _json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": m}})
        if method == "initialize":
            pv = params.get("protocolVersion")
            return ok({"protocolVersion": pv if pv in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "gideon"}})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            self._audit(ev="tools_list", client=rec["client"], profile=prof, ip=ip)
            return ok({"tools": [{"name": n, "description": T.TOOLS[n]["desc"], "inputSchema": T.input_schema(T.TOOLS[n])} for n in self._visible(prof)]})
        if method == "tools/call":
            return self._call(rec, mid, params, ip, ok, err)
        return err(-32601, "method not found")

    def _listed(self, prof: str) -> list[str]:
        return list(self.cfg["profile"].get(prof, {}).get("tools", []))

    def _enabled(self, cap_id: str) -> bool:
        cap = self.reg.capability(cap_id)
        return cap is not None and cap.enabled

    def _visible(self, prof: str) -> list[str]:
        out = []
        for n in self._listed(prof):
            t = T.TOOLS.get(n)
            if t is None or T.blocked(n, getattr(self.reg.capability(t["cap"]), "kind", None)):
                continue
            if t.get("owner_only") and prof != T.OWNER_PROFILE:
                continue
            if not self._enabled(t["cap"]):
                continue
            if t.get("tier") == T.CONFIRM and not (self._enabled(T.CONFIRM_CAP) and self._enabled(T.STATUS_CAP)):
                continue                       # can't send a confirm card / query the result = the whole critical-write class is off
            out.append(n)
        return out

    def _rid(self, prof: str, canon: str) -> str:
        """request_id for write tools. Clients restart JSON-RPC ids at 1 every session: a rid derived only from the request content would collide with old receipts days later
        and be replayed by the executor as a "fake success"; fixed time buckets make retries at bucket edges switch rid and execute again; a renewing sliding window would swallow
        the same command issued repeatedly within one authorization as retries. ⇒ Reuse the original rid for RID_WINDOW seconds from first sight, ⛔ not renewed; after that it's a new call.
        Memory only: retries after a restart are new calls (these write tools are close to idempotent; accepted, see the threats table)."""
        t = self.now()
        with self._rid_lock:
            if len(self._rids) > 2000:
                self._rids = {k: v for k, v in self._rids.items() if t - v[1] < RID_WINDOW}
            old = self._rids.get(canon)
            rid = old[0] if old and t - old[1] < RID_WINDOW else f"mcp-{prof}-{hashlib.sha256(f'{canon}|{t!r}|{secrets.token_hex(4)}'.encode()).hexdigest()[:24]}"
            if rid != (old or ("",))[0]:
                self._rids[canon] = (rid, t)   # first-seen time recorded only when generated; retries don't extend it
            return rid

    def _call(self, rec: dict, mid, params: dict, ip: str, ok, err) -> Resp:
        # identity is only this token's profile (rec); other body fields (claimed identity / whether it is an automated task) are never read
        name, prof, cid = params.get("name"), rec["profile"], rec["client"]
        if not isinstance(name, str) or name not in self._visible(prof):
            self._audit(ev="tool_not_allowed", client=cid, profile=prof, tool=str(name)[:60], ip=ip)
            self.alert(f"wl-{cid}", "有个应用想做它没被允许的事,已拒", "它要调用的功能不在它那一档的允许范围里,没有执行。",
                       "偶尔一次不用你做;反复出现可以删掉这个应用的授权。", f"客户端 {cid}(档 {prof})调 {_NAME_BAD.sub('?', str(name))[:40]}")
            if isinstance(name, str) and name in T.TOOLS and name not in self._listed(prof):   # another profile's tool: 403
                return _json(403, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "forbidden for this profile"}})
            return err(-32602, "unknown tool")
        args, bad = T.validate(name, params.get("arguments", {}))
        if args is None:
            self._audit(ev="tool_bad_args", client=cid, profile=prof, tool=name, why=bad)
            return err(-32602, bad)
        t = T.TOOLS[name]
        rid = None
        if t.get("tier") == T.CONFIRM:   # redelivery is stopped by open-task dedup; rid is new every time, never reused (an old receipt would replay as "card just sent")
            rid = f"mcp-{prof}-{secrets.token_hex(12)}"
        elif t["write"]:
            rid = self._rid(prof, json.dumps([name, args, mid, cid, rec["family"]], sort_keys=True, ensure_ascii=False))
        text = lambda body, is_error=False: ok({"content": [{"type": "text", "text": body}], "isError": is_error})
        if t.get("tier") == T.CONFIRM:
            return self._ask_confirm(rec, name, args, rid, ip, text)
        out = self.execute(t["cap"], T.cap_params(name, args), prof, rid)
        st = out.get("status")
        self._audit_call(rec, name, args, st, rid, ip)
        if st == "succeeded":
            return text(T.fit(T.filter_result(name, out.get("result"))))
        msg = {"unknown": "executed but not confirmed; do not retry", "needs_clarification": "invalid parameters"}.get(st, f"not done ({st})")
        return text(msg, True)

    def _audit_call(self, rec: dict, name: str, args: dict, status, rid, ip: str) -> None:
        self._audit(ev="tool_call", client=rec["client"], profile=rec["profile"], tool=name, status=status, request_id=rid, ip=ip,
                    args={k: (v if not isinstance(v, str) else f"<str {len(v)}>") for k, v in args.items()})

    def _ask_confirm(self, rec: dict, name: str, args: dict, rid: str, ip: str, text) -> Resp:
        """Critical write: ⛔ not executed, the executor only sends a confirm card; returns a task id. Same thing still pending (or unknown) -> the original task id."""
        day = ""
        if args.get("date") in ("today", "tomorrow"):   # relative date: after midnight it is a different thing
            day = datetime.fromtimestamp(self.now(), home_tz()).date().isoformat()
        key = hashlib.sha256(json.dumps([name, args, rec["client"], rec["family"], day], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        busy = text(json.dumps({"status": "already_requested",
                                "message": "a card for the same request is being sent; check later with task_result; do not call again."}, ensure_ascii=False), True)
        with self._confirm_lock:   # ⛔ no remote calls while holding the lock (one slow request would block other connections)
            if key in self._confirming:
                return busy
            self._confirming.add(key)
        try:
            prior = self.st.confirm_get(key)
            if prior:
                got = self.execute(T.STATUS_CAP, {"task_id": prior}, rec["profile"], None)
                state = (got.get("result") or {}).get("status")
                if state in OPEN_STATES or got.get("status") != "succeeded" and "no such task id" not in str(got.get("message")):
                    return text(json.dumps({"status": "already_requested", "task_id": prior,
                                            "message": "this was already requested and has no result yet; no new card sent. Check with task_result."}, ensure_ascii=False))
            return self._send_confirm(rec, name, args, rid, ip, text, key)
        finally:
            with self._confirm_lock:
                self._confirming.discard(key)

    def _send_confirm(self, rec: dict, name: str, args: dict, rid: str, ip: str, text, key: str) -> Resp:
        slot = self.lim.reserve("confirm-cards", int(self.L.get("confirm_per_hour", 12)), 3600)
        if slot is None:
            self._audit(ev="rate_limited", scope="confirm", client=rec["client"], ip=ip)
            self.alert("rate-confirm", "确认卡发得太多,已暂停受理", "一小时内要你确认的事超过上限,之后的都被拒了、没有执行。",
                       "不是你在让它做这些,就点下面的按钮关掉入口。", f"`{CLI} kill`")
            return text("too many confirmation requests; nothing was done", True)
        task = task_id_for(rid)
        self.st.confirm_set(key, task, CONFIRM_DEDUP_TTL)   # record before sending: if the process dies mid-send, redelivery doesn't send another
        out = self.execute(T.CONFIRM_CAP, {"tool": name, "args": json.dumps(args, ensure_ascii=False), "client": rec["client"],
                                           "family": rec["family"]}, rec["profile"], rid)
        st = out.get("status")
        self._audit_call(rec, name, args, st, rid, ip)
        if st == "succeeded":
            return text(json.dumps({"status": "confirm_card_sent", "task_id": task,
                                    "message": "confirm card sent: it runs only when the owner presses 「确认执行」. Nothing has changed yet; check the result with task_result, do not call again."},
                                   ensure_ascii=False))
        if st in ("unknown", "running"):
            return text(json.dumps({"status": "unknown", "task_id": task,
                                    "message": "the confirm card may or may not have been sent; do not retry, check with task_result."}, ensure_ascii=False), True)
        self.lim.undo("confirm-cards", slot)
        self.st.confirm_drop(key)
        return text(f"not sent, nothing was done: {str(out.get('message') or st)[:300]}", True)


# ———— http shell ————
def make_http_server(gw: Gateway, bind: str, port: int):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    slots = threading.BoundedSemaphore(MAX_CONCURRENT)

    class H(BaseHTTPRequestHandler):
        timeout = 10
        protocol_version = "HTTP/1.1"

        def version_string(self) -> str:
            return ""

        def log_message(self, *a):   # no stderr access log (audit covers it)
            pass

        def _serve(self):
            if gw.st.killed():   # kill switch on: don't even read the body
                return self._send(Resp(403, b'{"error":"closed"}', {"Content-Type": "application/json"}), close=True)
            n = self.headers.get("Content-Length")
            if self.headers.get("Transfer-Encoding"):   # an unread chunked body would stay on the keep-alive connection and be parsed as the next request → must close
                return self._send(Resp(411, b'{"error":"length_required"}', {"Content-Type": "application/json"}), close=True)
            try:
                size = int(n or 0)
            except ValueError:
                size = -1
            if size < 0 or size > gw.max_body:
                return self._send(Resp(413, b'{"error":"too_large"}', {"Content-Type": "application/json", "Connection": "close"}), close=True)
            body = self.rfile.read(size) if size else b""
            hdr = {k.lower(): v for k, v in self.headers.items()}
            n_auth = len(self.headers.get_all("Authorization") or [])
            self._send(gw.handle(Req(self.command, self.path, hdr, body, self.client_address[0], n_auth)))

        def _send(self, r: Resp, close: bool = False):
            self.send_response(r.status)
            for k, v in {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", **r.headers}.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(r.body)))
            if close:
                self.close_connection = True
            self.end_headers()
            if self.command != "HEAD":   # a body on HEAD makes the reverse proxy treat the extra bytes as the next response
                self.wfile.write(r.body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _serve

    class Srv(ThreadingHTTPServer):
        daemon_threads = True

        def process_request(self, request, client_address):
            """Take a slot on accept (not after reading headers): slow headers / idle keep-alive connections occupy at most MAX_CONCURRENT threads."""
            if not slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            gw.busy(+1)          # an accepted connection counts as in flight (even while still reading headers / body); the exit drain waits for it
            try:
                super().process_request(request, client_address)
            except BaseException:
                gw.busy(-1)
                slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                gw.busy(-1)
                slots.release()

    return Srv((bind, port), H)
