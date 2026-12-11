"""**Shape diagnosis** of the Authorization header when /mcp auth fails (design: docs/design/public-mcp-key.md, Troubleshooting).

Motivation: a client pasted a valid long-lived key and still got 401 bad_token; the audit had a single `why`, so there was no way to see what it sent
(its sandbox held a vault surrogate `hsurr:` + 32 chars that the egress proxy should have swapped for the real key; not swapped = the gateway receives the surrogate).

Returns only **secret-free** features: length, known prefix class (gk / hsurr / gp / other), presence of quotes / inner whitespace / duplicated Bearer /
non-ASCII / control chars, whether the charset is urlsafe, and auth header **names** from a fixed allowlist (others only counted). Never the value itself,
never any slice of it (not even the first chars or the scheme word), never a hash. "Would it match after stripping quotes / duplicate Bearer" is decided by State.diagnose and returned only as a class.
"""
from __future__ import annotations

import re

PREFIXES = (("gk_", "gk"), ("hsurr:", "hsurr"), ("gp_", "gp"))   # long-lived key / vault surrogate / probe credential
GK_LEN = 3 + 43                 # "gk_" + secrets.token_urlsafe(32)
QUOTES = "\"'`"
_URLSAFE = re.compile(r"[A-Za-z0-9_\-]*")
_AUTHISH = re.compile(r"auth|token|key|bearer|secret", re.I)
KNOWN_AUTH_HDRS = frozenset({"x-api-key", "api-key", "apikey", "x-auth-token", "x-access-token", "x-token", "token",
                             "x-authorization", "authentication", "proxy-authorization", "x-mcp-key", "x-goog-api-key"})


def kind(s: str) -> str:
    for p, k in PREFIXES:
        if s.startswith(p):
            return k
    return "other" if s else "empty"


def clean(tok: str) -> str:
    """Strip common paste mistakes: outer quotes, duplicated Bearer prefix, surrounding whitespace. Diagnosis only - never used to authenticate."""
    s = tok.strip()
    for _ in range(4):
        before = s
        if len(s) >= 2 and s[0] in QUOTES and s[-1] == s[0]:
            s = s[1:-1].strip()
        if s[:6].lower() == "bearer" and s[6:7].isspace():
            s = s[7:].strip()
        if s == before:
            break
    return s


def token_part(auth: str) -> tuple[str, str]:
    """-> (scheme class, token part). scheme: none / bearer / bearer_nospace (no space after Bearer) / raw (no scheme,
    value starts directly with a known prefix) / other (another scheme; the scheme word itself is never recorded - it may be the key)."""
    s = auth.strip()
    if not s:
        return "none", ""
    if s[:6].lower() == "bearer":
        if s[6:7].isspace():
            return "bearer", s[7:].strip()
        return "bearer_nospace", s[6:].lstrip(":= ")
    if kind(s.strip(QUOTES)) != "other":
        return "raw", s
    parts = s.split(None, 1)
    return "other", parts[1].strip() if len(parts) > 1 else ""


def shape(auth: str, headers: dict | None = None, n_auth: int = 0) -> dict:
    """Authorization header -> shape feature dict (safe to put in the audit). headers = all request headers (lowercase keys); only auth-like header **names** are taken;
    n_auth = number of Authorization headers in the request (from the HTTP layer; when >1 the gateway only sees the last one)."""
    scheme, tok = token_part(auth)
    d: dict = {"hdr_len": len(auth), "scheme": scheme}
    if n_auth > 1:
        d["auth_headers"] = n_auth
    if auth != auth.strip():
        d["outer_ws"] = True
    if "," in auth:   # A proxy merged two Authorization headers into one (RFC 9110 comma join)
        d["comma"] = True
    if tok:
        inner = clean(tok)
        d["tok_len"] = len(tok)
        d["kind"] = kind(inner)
        if inner != tok:
            d["clean_len"] = len(inner)
        if tok[0] in QUOTES or tok[-1] in QUOTES:
            d["quoted"] = True
        if "bearer" in tok.lower():
            d["dup_bearer"] = True
        if any(c.isspace() for c in tok):
            d["inner_ws"] = True
        if any(ord(c) > 127 for c in tok):
            d["non_ascii"] = True
        if any(ord(c) < 32 or ord(c) == 127 for c in tok):
            d["ctrl"] = True
        body = inner
        for p, _k in PREFIXES:
            if inner.startswith(p):
                body = inner[len(p):]
                break
        d["body_len"] = len(body)
        d["urlsafe"] = bool(_URLSAFE.fullmatch(body))
        if d["kind"] == "gk":
            d["gk_len_ok"] = len(inner) == GK_LEN
    authish = [k for k in (headers or {}) if k != "authorization" and _AUTHISH.search(k)]
    known = sorted(k for k in authish if k in KNOWN_AUTH_HDRS)
    if known:
        d["other_auth_hdrs"] = known   # Only header names from the fixed allowlist (e.g. x-api-key); never values
    if len(authish) > len(known):   # Names outside the allowlist are only counted: the name itself may be a mis-pasted credential (token-<value>); never record it
        d["other_auth_hdr_n"] = len(authish) - len(known)
    return d
