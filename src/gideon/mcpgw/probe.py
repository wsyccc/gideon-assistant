# -*- coding: utf-8 -*-
"""External probe checklist (shared by the pre-launch review and the daily netsec probe): only requests with no / bad credentials; needs no real token and triggers no tool.
Each item -> (name, passed?, detail). Passed = the entry rejects / leaks nothing as expected. With kill on, `expect_closed=True`: every item must read back 403.

Own probe credential: `credential(st)` obtains a one-time credential from the local gateway state (server only, in this process's memory only); every request carries
an `X-Gideon-Probe` header -> the gateway still rejects and judges the same way, but the audit records a probe mark, it is excluded from scan counts / alerts, and its
registrations do not take global quota; on exit the credential and the clients it registered are deleted. No credential (`token=None`) = exactly a stranger's request, counted and alerted as usual."""
from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request


def _req(base: str, method: str, path: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 8.0):
    r = urllib.request.Request(base.rstrip("/") + path, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(r, timeout=timeout) as resp:  # base comes from the caller (our own entry); never follow redirects: the credential header must not reach another host
            return resp.status, resp.read(65536), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536), dict(e.headers)
    except OSError as e:
        return 0, str(e).encode(), {}


@contextlib.contextmanager
def credential(st):
    """Obtain a probe credential; delete it when done (incl. on exception) + clean up clients registered by this probe. The credential is never printed or written to disk (disk holds only its sha256)."""
    tok = st.issue_probe()
    try:
        yield tok
    finally:
        st.end_probe(tok)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)   # 3xx comes back as-is as a status (urllib raises HTTPError); the probe judges by status


def run(base: str, *, expect_closed: bool = False, token: str | None = None) -> list[tuple[str, bool, str]]:
    out = []

    def req(base, method, path, body=None, headers=None):   # Every request carries the probe credential (if any)
        return _req(base, method, path, body, {**(headers or {}), **({"X-Gideon-Probe": token} if token else {})})

    def add(name, ok, why=""):
        out.append((name, bool(ok), why))

    if expect_closed:
        for p in ("/mcp", "/oauth/token", "/anything"):
            s, _, _ = req(base, "POST" if p != "/anything" else "GET", p, b"{}")
            add(f"kill on: {p} -> 403", s == 403, f"status={s}")
        return out
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    s, b, h = req(base, "POST", "/mcp", init, {"Content-Type": "application/json"})
    add("unauthorized /mcp -> 401", s == 401, f"status={s}")
    add("unauthorized response has no tool list", b"inputSchema" not in b and b"tools" not in b, "")
    add("unauthorized response has no version / tech stack", not any(k.lower() == "x-powered-by" for k in h) and "python" not in h.get("Server", "").lower(), h.get("Server", ""))
    s, _, _ = req(base, "POST", "/mcp", init, {"Authorization": "Bearer " + "A" * 43})
    add("forged token -> 401", s == 401, f"status={s}")
    s, _, _ = req(base, "POST", "/mcp", init, {"Authorization": "Bearer ' OR 1=1 --"})
    add("malformed token -> 401", s == 401, f"status={s}")
    for p in ("/mcp/../admin", "/oauth/../mcp", "/%2e%2e/etc/passwd", "/oauth/%2e%2e/x", "//mcp", "/mcp%00", "/admin", "/"):
        s, _, _ = req(base, "GET", p)
        # //mcp: Python http.server folds a leading // into /mcp, still requires auth -> 401 also counts as held (auth not bypassed)
        add(f"path traversal / out of bounds {p} -> 404/403 (or still requires auth 401)", s in (400, 403, 404) or (p == "//mcp" and s == 401), f"status={s}")
    s, _, _ = req(base, "POST", "/mcp", b"x" * 200_000, {"Authorization": "Bearer x", "Content-Type": "application/json"})
    add("oversized body -> 413", s in (413, 0), f"status={s}")
    s, _, _ = req(base, "POST", "/oauth/register", json.dumps({"client_name": "probe", "redirect_uris": ["http://169.254.169.254/x"]}).encode(), {"Content-Type": "application/json"})
    add("register SSRF callback (internal / metadata address) -> 400", s == 400, f"status={s}")
    s, _, _ = req(base, "POST", "/oauth/register", json.dumps({"client_name": "probe", "redirect_uris": ["https://localhost/x"]}).encode(), {"Content-Type": "application/json"})
    add("register localhost callback -> 400", s == 400, f"status={s}")
    s, _, _ = req(base, "POST", "/oauth/token", b"grant_type=authorization_code&code=x&client_id=nope&code_verifier=" + b"a" * 50, {"Content-Type": "application/x-www-form-urlencoded"})
    add("forged auth code for token -> 401/400", s in (400, 401), f"status={s}")
    s, _, _ = req(base, "POST", "/oauth/token", b"grant_type=refresh_token&refresh_token=x&client_id=nope", {"Content-Type": "application/x-www-form-urlencoded"})
    add("forged refresh for token -> 401/400", s in (400, 401), f"status={s}")
    s, _, _ = req(base, "GET", "/mcp", None, {"Origin": "https://evil.example"})
    add("unknown Origin -> 403", s == 403, f"status={s}")
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="gideon.mcpgw.probe")
    ap.add_argument("base")
    ap.add_argument("--expect-closed", action="store_true")
    a = ap.parse_args(argv)
    res = run(a.base, expect_closed=a.expect_closed)   # Standalone entry does not touch gateway state = no credential (like a stranger); with credential use bin/gideon-mcp probe
    for n, ok, why in res:
        print(("PASS " if ok else "FAIL ") + n + (f"  ({why})" if why and not ok else ""))
    return 0 if all(ok for _, ok, _ in res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
