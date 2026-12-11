# -*- coding: utf-8 -*-
"""Single login entry point for the EXS parent portal (MySchool). Every portal feature (announcement watch,
conference booking, homework, attendance, schedule, consent forms, ...) calls login(page) / ensure_logged_in(page)
here; never write a second login flow.

page is a cdp.Page-shaped object (navigate(url, wait) / evaluate(js)). Credentials reach memory only via secretstore:
never written to disk, argv, logs, or exception messages (exceptions keep only the type name).
Success criterion: after clicking login, location.pathname == /content/common/dashboard.php and the in-page graphql
my.recipientAnnouncements.total > 0.
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlparse

EXS_HOST = "exs.schoolportal.example"
DASH_PATH = "/content/common/dashboard.php"
DASH_URL = f"https://{EXS_HOST}{DASH_PATH}"
LOGIN_URL = f"https://{EXS_HOST}/auth/login"
SECRET_USER, SECRET_PASS = "exs.portal.username", "exs.portal.password"
SETTLE = 8.0
# Login form element ids: email / password / login button
F_USER, F_PASS, F_BTN = "login_user_email", "login_user_password", "login_login"

PROBE_QUERY = ('query probe($boundary: Boundary!, $filter: Announcements_RecipientAnnouncementFilter!) '
               '{ my { recipientAnnouncements(filter: $filter, boundary: $boundary) { total } } }')
PROBE_VARS = {"boundary": {"offset": 0, "limit": 1}, "filter": {"publishedOnOrAfter": None, "publishedOnOrBefore": None}}

GRAPHQL_JS = ("fetch('/graphql',{method:'POST',credentials:'same-origin',headers:{'content-type':'application/json'},"
              "body:%s}).then(r=>r.text().then(t=>JSON.stringify([r.status,t])))")


class PortalError(RuntimeError):
    """kind: login (login failed / page changed / credentials unavailable) or fetch."""

    def __init__(self, msg: str, kind: str = "login"):
        super().__init__(msg)
        self.kind = kind


def load_creds() -> tuple[str, str]:
    from gideon import secretstore
    try:
        st = secretstore.load_store()
        return st.get_value(SECRET_USER), st.get_value(SECRET_PASS)
    except secretstore.SecretError as e:
        raise PortalError(f"EXS login: credentials unavailable ({str(e)[:80]})") from None


#: Read-only allowlist: in-page graphql may only send these operationNames, and the query must start with `query`.
#: Register any new read-only operation here.
ALLOWED_OPERATIONS = frozenset({"probe", "getRecipientAnnouncementsForListView"})


def assert_read_only(body: str) -> None:
    """Code-level read-only gate: every operation must be an allowlisted operationName, start with `query`,
    and contain no mutation / subscription."""
    try:
        d = json.loads(body)
    except (TypeError, ValueError):
        raise ValueError("read-only: graphql body is not JSON") from None
    ops = d if isinstance(d, list) else [d]
    if not ops:
        raise ValueError("read-only: graphql body is empty")
    for op in ops:
        q = op.get("query") if isinstance(op, dict) else None
        name = op.get("operationName") if isinstance(op, dict) else None
        if not isinstance(q, str) or not q.lstrip().startswith("query"):
            raise ValueError("read-only: only GraphQL queries are allowed")
        low = q.lower()
        if "mutation" in low or "subscription" in low:
            raise ValueError("read-only: GraphQL mutation / subscription not allowed")
        if name not in ALLOWED_OPERATIONS:
            raise ValueError(f"read-only: operationName {name!r} is not allowlisted")


def graphql_raw(page, body: str) -> tuple[int | None, str]:
    """In-page POST /graphql (same origin, never touches cookies). Allowlisted queries only (assert_read_only)."""
    assert_read_only(body)
    raw = page.evaluate(GRAPHQL_JS % json.dumps(body))
    try:
        status, text = json.loads(raw)
    except (TypeError, ValueError):
        raise PortalError("in-page graphql returned no result", "fetch") from None
    return status, text


def probe_total(page) -> int:
    """Login probe: my.recipientAnnouncements.total; expired / unexpected -> 0."""
    body = json.dumps([{"operationName": "probe", "variables": PROBE_VARS, "query": PROBE_QUERY}])
    try:
        status, text = graphql_raw(page, body)
        if status != 200:
            return 0
        d = json.loads(text)
        return int((d[0] if isinstance(d, list) else d)["data"]["my"]["recipientAnnouncements"]["total"])
    except (PortalError, ValueError, KeyError, TypeError, IndexError):
        return 0


def on_dashboard(page) -> bool:
    return (page.evaluate("location.pathname") or "") == DASH_PATH


def login(page, creds: tuple[str, str] | None = None, *, settle: float | None = None) -> None:
    """Fill and submit the login form; success only if the dashboard and graphql total>0 read back,
    otherwise raise PortalError(kind=login)."""
    user, pw = creds if creds is not None else load_creds()
    js = ("(()=>{const set=(id,v)=>{const e=document.getElementById(id); if(!e) return false;"
          "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,v);"
          "e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));return true};"
          f"return set('{F_USER}',{json.dumps(user)})&&set('{F_PASS}',{json.dumps(pw)})}})()")
    try:
        page.navigate(LOGIN_URL, 5)
        if on_dashboard(page) and probe_total(page) > 0:      # login page redirected to dashboard = session still alive (observed); no form to fill
            return
        if not page.evaluate(js):
            raise PortalError("EXS login page lacks the expected inputs (page changed?)")
        page.evaluate(f"(()=>{{const b=document.getElementById('{F_BTN}'); if(!b) return false; b.click(); return true}})()")
        time.sleep(SETTLE if settle is None else settle)
        if not on_dashboard(page):
            raise PortalError("EXS login did not reach the dashboard (wrong password / captcha / page changed)")
        if probe_total(page) <= 0:
            raise PortalError("EXS login: graphql total=0 after login (no data read back)")
    except PortalError:
        raise
    except Exception as e:                                # never leak credentials in the message: type name only
        raise PortalError(f"EXS login error ({type(e).__name__})") from None


def logged_in(page) -> bool:
    page.navigate(DASH_URL, 6)
    u = urlparse(page.evaluate("location.href") or "")
    return u.hostname == EXS_HOST and u.path == DASH_PATH and probe_total(page) > 0


def ensure_logged_in(page, creds: tuple[str, str] | None = None) -> bool:
    """Reuse the session if logged in, else run login. Returns True if a login actually happened."""
    if logged_in(page):
        return False
    login(page, creds)
    return True
