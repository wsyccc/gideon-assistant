# -*- coding: utf-8 -*-
"""Single entry point for programmatic MyCity (City of Example City) login. Feature card docs/features/mycity.md, design doc docs/design/mycity.md.

ForgeRock AM REST (default tree, verified live): POST authenticate with an empty body -> NameCallback (username) -> PasswordCallback (password) ->
email OTP step (after the password the city sends a code to the Hotmail inbox) -> returns {"tokenId": ...}. The data API api.city.example takes
`Authorization: <raw tokenId>` (no prefix: a CorCustomer prefix returned 401). Sessions expire after 30 min idle / ~2 h max; log out when done.

- Only connects to https hosts in `HOSTS`, no redirects; cookies (load-balancer stickiness amlbcookie etc.) live only in this login's in-memory CookieJar.
- Username = the Hotmail address that receives the OTP (caller reads it from the registry, `otpmail.mailbox_user`; no address in code).
- The password is read only from the server secret store `mycity.password` into memory; tokenId / password / OTP never go into logs, state or exception text.
- Each input is submitted at most once per login: being asked for the password / OTP again in the same flow = rejected (never loop and resubmit; avoids lockout).
"""
from __future__ import annotations

import html
import http.client
import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, unquote, urlparse

AM = "https://login.city.example/am/json/realms/root/realms/cor"
AUTH_URL = AM + "/authenticate"
LOGOUT_URL = AM + "/sessions/?_action=logout"
ACTIVITIES_URL = "https://api.city.example/api/v1/mycommunity/myactivities"
HOSTS = frozenset({"login.city.example", "api.city.example"})
PASSWORD_SECRET = "mycity.password"
RUNS_ON = "server"
COOKIE = "iPlanetDirectoryPro"                    # serverinfo cookieName (tokenId goes in this header on logout)
UA = "Gideon-mycity/0.1 (personal read-only)"
AUTH_HEADERS = {"Content-Type": "application/json", "Accept": "application/json",
                "Accept-API-Version": "resource=2.1, protocol=1.0"}
TIMEOUT_S = 30
RESP_MAX = 4_000_000
ERROR_BODY_MAX = 16_384
ERROR_EXCERPT_MAX = 1000
PRIVATE_FIELD_RE = re.compile(
    r"token|password|passwd|secret|cookie|authorization|api.?key|auth.?id|session.?id|otp|"
    r"verification.?code|pass.?code|client.?name|customer|user.?name|participant|member|"
    r"email|phone|address|birth|(?:first|last|full).?name|^name$",
    re.I,
)
MAX_STEPS = 8
TOKEN_RE = re.compile(r"[A-Za-z0-9._*~\-]{20,4096}")      # only use an AM tokenId of this shape (never let CR / LF into a request header)
CODE_RE = re.compile(r"[0-9A-Za-z]{4,10}")

# Prompt / button word lists include Chinese alternatives on purpose (the login page may be localised).
OTP_PROMPT = re.compile(r"one[\s-]*time|\botp\b|pass\s*code|verification|security\s*code|\bcode\b|验证码", re.I)
INPUT_TYPES = ("NameCallback", "PasswordCallback", "ValidatedCreatePasswordCallback", "TextInputCallback",
               "StringAttributeInputCallback")
INFO_TYPES = ("TextOutputCallback", "HiddenValueCallback", "MetadataCallback")
GO_RE = re.compile(r"submit|verify|continue|next|log\s*in|sign\s*in|confirm|\bok\b|提交|确认|登录", re.I)
NOGO_RE = re.compile(r"resend|request|again|send\s+new|new\s+code|cancel|back|skip|重发|取消|返回", re.I)
EMAIL_RE = re.compile(r"e-?mail|邮件|邮箱", re.I)


class LoginError(Exception):
    """kind: secret (secret store unavailable / not on server) / password (rejected) / otp (code not received or rejected) / http (network, 5xx) /
    format (login step unrecognised; shape holds each step's callback types and prompts, never values) / api (data API rejects tokenId or returns non-JSON)."""

    def __init__(self, msg: str, kind: str, shape=None):
        super().__init__(msg)
        self.kind, self.shape = kind, shape or []


# ---------------------------------------------------------------- HTTP (allow-listed hosts, no redirects, in-memory cookies only)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LoginError(f"MyCity returned a redirect ({code}), refused", "http")


def check_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in HOSTS or u.port or u.username or u.password:
        raise LoginError("not an allow-listed MyCity URL, refused", "http")


class Http:
    """One per login: send(method, url, headers, body) -> (status, response bytes); default urllib + in-memory CookieJar."""

    def __init__(self, send=None):
        self.jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect)
        self._send = send or self._urllib

    def _urllib(self, method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": UA, **headers})
        try:
            with self._opener.open(req, timeout=TIMEOUT_S) as r:
                return r.status, r.read(RESP_MAX + 1)
        except LoginError:
            raise
        except urllib.error.HTTPError as e:
            try:
                with e:
                    raw = e.read(RESP_MAX + 1)
            except (OSError, http.client.HTTPException):
                raw = b""
            return e.code, raw
        except (OSError, http.client.HTTPException, ValueError) as e:   # never include the exception text (may contain URL / headers)
            raise LoginError(f"cannot reach MyCity: {type(e).__name__}", "http") from None

    def call(self, method: str, url: str, headers: dict, body: bytes | None = None, *, on_400=None):
        """-> (status, JSON or None)."""
        check_url(url)
        status, raw = self._send(method, url, headers, body)
        if status == 400 and on_400 is not None:
            on_400(raw or b"")
            return status, None
        if len(raw or b"") > RESP_MAX:
            raise LoginError("MyCity response too large", "format")
        try:
            return status, json.loads(raw) if raw else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            return status, None


# ---------------------------------------------------------------- recognising steps from callbacks

def _out(cb: dict, name: str):
    outs = cb.get("output")
    for o in outs if isinstance(outs, list) else []:      # output not a list (number / object): treat as empty, never raise TypeError past the backoff
        if isinstance(o, dict) and o.get("name") == name:
            return o.get("value")
    return None


def prompt_of(cb: dict) -> str:
    v = _out(cb, "prompt")
    return v if isinstance(v, str) else ""


def kind_of(cb: dict) -> str:
    """What a callback wants: username / password / otp / confirm / choice / info / unknown."""
    t, p = str(cb.get("type") or ""), prompt_of(cb)
    if t in INPUT_TYPES:
        if OTP_PROMPT.search(p):
            return "otp"
        if t == "NameCallback":
            return "username"
        if t == "PasswordCallback" and (not p or re.search(r"password|密码", p, re.I)) \
                and not re.search(r"\bnew\b|confirm|re-?enter|repeat|again|新密码|确认|再输", p, re.I):
            return "password"                            # new-password / confirm-password fields do not count: never submit the current password as a new one
        return "unknown"
    if t in INFO_TYPES:
        return "info"
    if t == "ConfirmationCallback":
        return "confirm"
    if t == "ChoiceCallback":
        return "choice"
    return "unknown"


def shape(d) -> list[dict]:
    """A step's callbacks -> [{type, prompt, options, message}] (for logs / alerts, never values)."""
    out = []
    cbs = d.get("callbacks") if isinstance(d, dict) else None
    for cb in cbs if isinstance(cbs, list) else []:
        if not isinstance(cb, dict):
            continue
        item = {"type": str(cb.get("type") or "")[:40], "prompt": prompt_of(cb)[:80]}
        opts = _out(cb, "options") or _out(cb, "choices")
        if isinstance(opts, list):
            item["options"] = [str(o)[:40] for o in opts[:6]]
        if cb.get("type") == "TextOutputCallback":
            item["message"] = str(_out(cb, "message") or "")[:160]
        out.append(item)
    return out


def _set(cb: dict, value) -> None:
    ins = cb.get("input")
    if not isinstance(ins, list) or not ins or not isinstance(ins[0], dict):
        raise LoginError(f"login step {str(cb.get('type'))[:40]} has no input field", "format")
    ins[0]["value"] = value


def _pick(options, default, want, *, strict: bool = False) -> int | None:
    """Pick the option matching want that is not "resend / cancel"; otherwise the default (which also must not be resend / cancel); neither -> None.
    strict (choosing the code delivery method): only accept a want match, never fall back to the default (often SMS, so the code would not reach the mailbox)."""
    opts = [str(o) for o in options] if isinstance(options, list) else []
    for i, o in enumerate(opts):
        if want.search(o) and not NOGO_RE.search(o):
            return i
    if strict:
        return None
    ok = isinstance(default, int) and not isinstance(default, bool) and 0 <= default < len(opts)
    return default if ok and not NOGO_RE.search(opts[default]) else None


def kinds(d: dict) -> list[str]:
    return [kind_of(cb) for cb in d.get("callbacks") or [] if isinstance(cb, dict)]


# ---------------------------------------------------------------- login

def _post(http, body: dict | None, step: str):
    try:
        data = json.dumps(body or {}).encode()
    except (TypeError, ValueError):
        raise LoginError("login request body not JSON-encodable", "format") from None
    status, d = http.call("POST", AUTH_URL, AUTH_HEADERS, data)
    if status == 401:
        kind = {"password": "password", "otp": "otp"}.get(step, "http")
        why = {"password": "password rejected (Login failure)", "otp": "OTP rejected or expired"}.get(step, "login rejected")
        raise LoginError(f"MyCity {why}", kind)
    if status == 429 or status >= 500:
        raise LoginError(f"MyCity login service error (HTTP {status})", "http")
    if status != 200 or not isinstance(d, dict):
        raise LoginError(f"MyCity login response unrecognised (HTTP {status})", "format", [shape(d)])
    return d


def login(http, *, user: str, password, otp, clock=time.time, log=lambda s: None) -> str:
    """Walk the login tree -> tokenId. user = username; password() -> password (read only when needed); otp(since) -> code (since = moment the password was submitted,
    only later emails count). Each input is submitted once per login; an unrecognised step -> LoginError(format, with shape)."""
    d = _post(http, None, "start")
    given: set[str] = set()
    since = None
    steps: list = []
    for n in range(MAX_STEPS + 1):
        tok = d.get("tokenId")
        if isinstance(tok, str):
            if not TOKEN_RE.fullmatch(tok):
                raise LoginError("MyCity tokenId unrecognised", "format")
            return tok
        if n == MAX_STEPS:
            break
        cbs = d.get("callbacks")
        if not isinstance(cbs, list) or not cbs or not isinstance(d.get("authId"), str):
            raise LoginError("MyCity login response has neither tokenId nor a next step", "format", steps)
        steps.append(shape(d))
        if not all(isinstance(cb, dict) for cb in cbs):
            raise LoginError("MyCity login step has an unrecognised callback", "format", steps)
        ks = kinds(d)
        log(f"login steps: {'/'.join(ks)}")
        ask = [k for k in ks if k in ("username", "password", "otp")]
        if "unknown" in ks or not (ask or any(k in ("confirm", "choice") for k in ks)):   # only info, nothing to submit = unrecognised
            raise LoginError("MyCity login has an extra unrecognised step", "format", steps)
        if len(ask) != len(set(ask)):                    # two password / two OTP fields in one step: never guess, never read two emails
            raise LoginError("MyCity login asked for the same input twice in one step", "format", steps)
        again = [k for k in ask if k in given]
        if again:
            k = again[0]
            raise LoginError({"password": "MyCity asked for the password again (previous one rejected)", "otp": "MyCity asked for the OTP again (previous one rejected)",
                              "username": "MyCity asked for the username again (login reset)"}[k],
                             k if k != "username" else "password" if "password" in given else "format", steps)
                             # asked for the username again after the password = password rejected; before the password was submitted it must not be recorded as a bad password (that would stop logins until it changes)
        step = "otp" if "otp" in ask else "password" if "password" in ask else "username" if ask else "choose"
        for cb in cbs:
            k = kind_of(cb)
            if k == "username":
                _set(cb, user)
            elif k == "password":
                _set(cb, password())
                since = clock()
            elif k == "otp":
                code = otp(since if since is not None else clock() - 300)
                if not isinstance(code, str) or not CODE_RE.fullmatch(code):
                    raise LoginError("no OTP received", "otp", steps)
                _set(cb, code)
            elif k == "confirm":
                i = _pick(_out(cb, "options"), _out(cb, "defaultOption"), GO_RE)
                if i is None:
                    raise LoginError("login confirm button unrecognised", "format", steps)
                _set(cb, i)
            elif k == "choice":
                i = _pick(_out(cb, "choices"), _out(cb, "defaultChoice"), EMAIL_RE, strict=True)
                if i is None:
                    raise LoginError("no email option among login methods", "format", steps)
                _set(cb, i)
        given.update(ask)
        d = _post(http, d, step)
    raise LoginError(f"MyCity login exceeded {MAX_STEPS} steps", "format", steps)


def _error_excerpt(raw: bytes, private) -> str:
    """Keep only a bounded, redacted excerpt; never hand the raw upstream error text to exceptions, notifications or models."""
    if not raw or len(raw) > ERROR_BODY_MAX:
        return "(empty response body)" if not raw else "(response body too large, not excerpted)"
    from gideon.agents.mistakebook import redact_text

    secrets = sorted({value for value in private if value}, key=len, reverse=True)

    def clean(text: str) -> str:
        for value in secrets:
            text = text.replace(value, "<redacted>")
        text = unquote(html.unescape(text))
        for value in secrets:
            text = text.replace(unquote(html.unescape(value)), "<redacted>")
        return redact_text(text)

    def scrub_json(value):
        if isinstance(value, dict):
            return {clean(k): "<redacted>" if PRIVATE_FIELD_RE.search(k) else scrub_json(v) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub_json(item) for item in value]
        if isinstance(value, str):
            return clean(value)
        return "<redacted>" if str(value) in secrets else value

    text = raw.decode("utf-8-sig", errors="replace")
    try:
        excerpt = json.dumps(scrub_json(json.loads(text)), ensure_ascii=False)
    except ValueError:
        excerpt = clean(text)
    except RecursionError:
        return "(response body nested too deep, not excerpted)"
    return excerpt if len(excerpt) <= ERROR_EXCERPT_MAX else excerpt[:ERROR_EXCERPT_MAX] + "…"


def activities(http, token: str, *, log=lambda s: None, private=()):
    """GET my courses -> JSON (raw). 401 / 403 = tokenId rejected (api); non-JSON = API changed (api)."""
    if not TOKEN_RE.fullmatch(token or ""):
        raise LoginError("tokenId unrecognised", "api")
    headers = {"Authorization": token, "Accept": "application/json"}

    def report(raw: bytes):
        url = urlparse(ACTIVITIES_URL)
        request = {"method": "GET", "url": url._replace(query="", fragment="").geturl(),
                   "query_fields": [key for key, _ in parse_qsl(url.query, keep_blank_values=True)],
                   "headers": sorted({"User-Agent", *headers}), "accept": headers["Accept"], "body": False,
                   "authorization_format": "raw tokenId"}
        scrubbed = _error_excerpt(raw, (token, *private, *(c.value for c in http.jar)))
        log("MyCity my-courses HTTP 400 " + json.dumps(
            {"request": request, "response_excerpt": scrubbed, "response_bytes": len(raw)}))

    status, d = http.call("GET", ACTIVITIES_URL, headers, on_400=report)
    if status in (401, 403):
        raise LoginError(f"MyCity data API rejected this login (HTTP {status})", "api")
    if status == 429 or status >= 500:
        raise LoginError(f"MyCity data API error (HTTP {status})", "http")
    if status != 200 or d is None:
        raise LoginError(f"MyCity data API response unrecognised (HTTP {status})", "api")
    return d


def logout(http, token: str) -> bool:
    """Log out (invalidate tokenId); never raises on failure (the session expires after 30 min idle)."""
    if not TOKEN_RE.fullmatch(token or ""):
        return False
    try:
        status, _ = http.call("POST", LOGOUT_URL, {COOKIE: token, "Content-Type": "application/json",
                                                   "Accept-API-Version": "resource=3.1, protocol=1.0"}, b"{}")
    except LoginError:
        return False
    return status == 200


def _here(host_id) -> str:
    if host_id is None:
        from gideon.hostid import host_id
    try:
        return host_id()
    except Exception:                                    # cannot identify this machine = not the server
        return "?"


def read_password(host_id=None, get=None) -> str:
    """Secret store -> password (only on RUNS_ON; never pulled to another machine)."""
    here = _here(host_id)
    if here != RUNS_ON:
        raise LoginError(f"MyCity password is only readable on {RUNS_ON}, this host is {here}", "secret")
    if get is None:
        from gideon import secretstore
        get = secretstore.get
    try:
        v = str(get(PASSWORD_SECRET) or "")
    except Exception as e:                               # never include the exception text
        raise LoginError(f"secret store unavailable for {PASSWORD_SECRET} ({type(e).__name__})", "secret") from None
    if not v or "\n" in v or "\r" in v:
        raise LoginError(f"secret {PASSWORD_SECRET} is empty or contains a newline", "secret")
    return v


def password_digest(digest=None) -> str:
    """sha256 of the stored password (computed in the store, value not fetched; used to record "this password was rejected"). Unavailable -> ""."""
    try:
        if digest is None:
            from gideon import secretstore
            digest = secretstore.load_store().digest
        return str(digest(PASSWORD_SECRET) or "")
    except Exception:                                    # sha unavailable = cannot tell whether it changed; caller treats it as unchanged
        return ""


def session(fn, *, user: str, password, otp, http=None, log=lambda s: None, clock=time.time):
    """Log in -> fn(http, token) -> log out (also on fn error). -> fn's result."""
    h = http or Http()
    token = login(h, user=user, password=password, otp=otp, clock=clock, log=log)
    try:
        return fn(h, token)
    finally:
        log("logout: " + ("ok" if logout(h, token) else "failed (the session expires after 30 min idle)"))
