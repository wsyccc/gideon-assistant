# -*- coding: utf-8 -*-
"""Read-only tools for diagnosing system threads: read allowlisted evidence files and run allowlisted read-only commands. No writes.

- File allowlist = the notification's registered `evidence_paths` (notify.toml category -> notify_ctx) + global read-only roots
  (swscan under the state dir, network-audit data `NETSEC_READ`); paths are resolved first (following symlinks / `..`) and then
  compared, anything outside is rejected; at most `MAX_BYTES` per read, with a "truncated" note beyond that; json files get a top-level summary.
- Command allowlist = exact argv-prefix match (`READ_CMDS`), no shell; timeout / output limit; anything else is rejected.
- Every result is a dict (status ok / rejected / failed + message / content) fed straight back to the model.
"""
from __future__ import annotations

import json
import os
import shlex
import ipaddress
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ..config import REPO_ROOT

MAX_BYTES = 24000
CMD_TIMEOUT = 120
# Read-only commands: name -> bin/gideon-dev argv prefix (may be followed by a model-supplied arg string, split by shlex; no shell metacharacters / other flags)
READ_CMDS = {
    "knowledge_recall": ("knowledge", "recall"),
    "knowledge_list": ("knowledge", "list"),
    "deploy_check": ("deploy", "check"),
    "status": ("status",),
    "backlog_list": ("backlog", "list"),
}
#: Home network audit data (server): audit results, evidence batches (triage-evidence / recent-reports), ASN cache, router device-name table
#: (state/devices.json = custom_clientlist + leases + ARP). System threads asking "what's up with this device / IP" can read these with or without
#: notification context. Only these subpaths: the audit directory itself holds the router private key (router-conntrack-key).
NETSEC_HOME = "~/services/home-network-monitor"
NETSEC_READ = tuple(f"{NETSEC_HOME}/{x}" for x in ("state", "reports", "cache", "latest.json", "latest.txt"))
TOOL_FILE, TOOL_CMD, TOOL_URL = "read_evidence_file", "run_readonly", "probe_upstream"
#: Elsa's knowledge search: read-only local keyword recall (= run_readonly knowledge_recall); system threads already have run_readonly
TOOL_KNOW = "knowledge_search"
READ_TOOLS = (TOOL_FILE, TOOL_CMD, TOOL_URL)
URL_TIMEOUT = 15
URL_HEADERS = ("last-modified", "date", "etag", "content-length", "content-type", "age")
SPECS = [
    {"type": "function", "function": {
        "name": TOOL_FILE,
        "description": "[gideon/read] Read-only: read an evidence file registered for this notification (or a global read-only directory). When the data is in the evidence, read it before answering; do not report a capability gap.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "absolute path of the evidence file (see the 【证据文件】 section)"}},
                       "required": ["path"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": TOOL_CMD,
        "description": "[gideon/read] Read-only commands (bin/gideon-dev queries): " + ", ".join(READ_CMDS) + ". Cannot write or change config.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "enum": list(READ_CMDS)},
            "args": {"type": "string", "description": "extra args (e.g. keywords for knowledge_recall), may be empty"}},
            "required": ["name"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": TOOL_KNOW,
        "description": "[gideon/read] Read-only: search the Gideon knowledge base (known pitfalls / site facts / owner decisions); keyword recall of the top cards. Search before answering when you need the full text of knowledge referenced by a usage card, or when unsure.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "keywords, space-separated (Chinese or English)"}},
                       "required": ["query"], "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": TOOL_URL,
        "description": "[gideon/read] Read-only: send one HEAD to the notification's upstream source_url and return the HTTP status and Last-Modified / ETag etc. headers (to tell whether upstream published late). Public https only, no redirects.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"], "additionalProperties": False}}},
]
_BAD = set(";|&$`><\n\\")


def _under(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def allowed_roots(ctx_paths) -> list[Path]:
    out = []
    from ..agents.base import state_dir
    for s in list(ctx_paths or ()) + [str(state_dir() / "swscan"), *NETSEC_READ]:   # global read-only roots: swscan summary, network audit data
        try:
            out.append(Path(os.path.expanduser(s)).resolve())
        except (OSError, RuntimeError):
            pass
    return out


def fleet_digest(d: dict) -> str:
    """Digest view of fleet.json (swscan summary, ~150KB): machine -> environment path (where) -> matched packages (severity), dropping verbose fields like key / text / cmd."""
    out = []
    for host, h in (d.get("hosts") or {}).items():
        by: dict[str, list[str]] = {}
        for f in h.get("findings") or []:
            by.setdefault(f.get("where", "?"), []).append(f"{f.get('pkg_label') or f.get('pkg_key')}({f.get('severity')})")
        out.append(f"## {host} ok={h.get('ok')} envs={h.get('envs')} matched_envs={len(by)}" + (f" error={h.get('error')}" if h.get("error") else ""))
        out += [f"- {w}: " + ", ".join(sorted(set(p))) for w, p in sorted(by.items())]
    return "\n".join(out)


def read_file(path: str, ctx_paths) -> dict:
    roots = allowed_roots(ctx_paths)
    try:
        p = Path(os.path.expanduser(path or "")).resolve()
    except (OSError, RuntimeError, ValueError):
        return {"status": "rejected", "message": "invalid path"}
    if not any(_under(p, r) for r in roots):
        return {"status": "rejected", "message": f"not in the read-only allowlist: {path} (allowlist: {[str(r) for r in roots]})"}
    if p.is_dir():
        try:
            return {"status": "ok", "content": "\n".join(sorted(x.name for x in p.iterdir())[:200])}
        except OSError as e:
            return {"status": "failed", "message": f"failed to read directory: {type(e).__name__}"}
    try:
        size = p.stat().st_size
        data = p.read_bytes()
    except OSError as e:
        return {"status": "failed", "message": f"cannot read {path}: {type(e).__name__} (say honestly it could not be read; do not invent)"}
    text = data.decode("utf-8", "replace")
    if p.name == "fleet.json":
        try:
            text = "(digest view: machine -> environment path -> matched packages; ownership shows in the path, e.g. acme/acme-backend = team repo)\n" + fleet_digest(json.loads(data))
        except (ValueError, AttributeError):
            pass
    if len(text) > MAX_BYTES and p.suffix == ".json":
        try:
            d = json.loads(data)
        except ValueError:
            d = None
        if isinstance(d, dict):   # large json: truncating the first N chars would drop later keys (e.g. threat_feed in latest.json) -> give each top-level key a slice
            per = max(500, MAX_BYTES // max(len(d), 1) - 40)
            text = "(per-key view of a large json: first %d chars of each top-level key)\n" % per + "\n".join(
                f"## {k}: " + json.dumps(v, ensure_ascii=False)[:per] for k, v in d.items())
    res: dict = {"status": "ok", "bytes": size, "content": text[:MAX_BYTES]}
    if len(text) > MAX_BYTES:
        res["truncated"] = f"truncated: showing the first {MAX_BYTES} of {len(text)} chars (file {size} bytes)"
    if p.suffix == ".json" and size <= 5_000_000:
        try:
            d = json.loads(data)
        except ValueError:
            d = None
        if isinstance(d, dict):
            res["summary"] = {k: (f"dict[{len(v)}]" if isinstance(v, dict) else f"list[{len(v)}]" if isinstance(v, list) else v)
                              for k, v in d.items()}
    return res


def run_cmd(name: str, args: str = "", *, runner=None) -> dict:
    base = READ_CMDS.get(name)
    if base is None:
        return {"status": "rejected", "message": f"not in the read-only command allowlist: {name} (available: {list(READ_CMDS)})"}
    if any(c in _BAD for c in args or ""):
        return {"status": "rejected", "message": "args contain shell metacharacters; rejected"}
    try:
        extra = shlex.split(args or "")
    except ValueError:
        return {"status": "rejected", "message": "unbalanced quotes in args"}
    if any(x.startswith("-") and x not in ("--expert", "--json") for x in extra):
        return {"status": "rejected", "message": "read-only commands allow only the --expert / --json extra flags"}
    argv = [str(REPO_ROOT / "bin" / "gideon-dev"), *base, *extra]
    try:
        r = (runner or subprocess.run)(argv, capture_output=True, text=True, timeout=CMD_TIMEOUT, check=False,
                                       stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"status": "failed", "message": f"command failed to run: {type(e).__name__}"}
    out = (r.stdout or "") + (("\n[stderr] " + r.stderr[-800:]) if r.returncode else "")
    res = {"status": "ok" if r.returncode == 0 else "failed", "rc": r.returncode, "content": out[:MAX_BYTES]}
    if len(out) > MAX_BYTES:
        res["truncated"] = "output truncated"
    return res


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


def probe_url(url: str, *, opener=None, resolver=None) -> dict:
    """Read-only upstream reachability probe: HEAD only, public https only, no redirects, no credentials; returns status + key response headers."""
    u = urllib.parse.urlsplit(url or "")
    if u.scheme != "https" or not u.hostname or u.username or u.password:
        return {"status": "rejected", "message": "only https URLs without credentials are allowed"}
    if not (resolver or _public_host)(u.hostname):
        return {"status": "rejected", "message": "host does not resolve or is not a public address"}
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "gideon-probe/1"})
    try:
        r = (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=URL_TIMEOUT)
        code, hdrs = r.status, r.headers
    except urllib.error.HTTPError as e:
        code, hdrs = e.code, e.headers
    except (OSError, ValueError) as e:
        return {"status": "failed", "message": f"probe failed: {type(e).__name__}"}
    return {"status": "ok", "http_status": code, "headers": {k: hdrs.get(k) for k in URL_HEADERS if hdrs.get(k)}}


KNOW_TOP, KNOW_BODY = 3, 1500


def knowledge_search(query: str, *, root: Path | None = None) -> dict:
    """In-process read-only search of the local knowledge cache `knowledge/<expert>/<slug>.md`. Deliberately not via the CLI / Store:
    that path flushes the outbox and refreshes / deletes cache files, so it is not a pure read. Ranking matches `knowledge recall`;
    the top KNOW_TOP cards include (truncated) bodies."""
    from ..dev import knowledge as K
    q = (query or "").strip()
    if not q:
        return {"status": "rejected", "message": "keywords required"}
    root = root or REPO_ROOT
    items = []
    for f in sorted((root / K.DIR).glob("*/*.md")):
        try:
            items.append(K.parse(root, f))
        except (K.KnowledgeError, OSError, ValueError):
            continue
    if not items:
        return {"status": "failed", "message": "no local knowledge cache (knowledge/ is empty)"}
    hits = [c for score, c in K._rank(items, q, top=KNOW_TOP) if score > 0]
    return {"status": "ok", "content": "\n\n".join(
        f"[{c.expert}/{c.slug}]({c.kind}){c.title} —— {c.summary}\n{c.body[:KNOW_BODY]}" for c in hits) or "(no matches)"}


def know_tools(*, root: Path | None = None) -> dict:
    """Elsa's knowledge-search tool (only this one; pure read of the local cache)."""
    return {TOOL_KNOW: lambda a: knowledge_search(str(a.get("query", "") or ""), root=root)}


def make_tools(ctx_paths, *, runner=None, opener=None) -> dict:
    """-> {tool name: callable(args dict) -> dict}, passed to agent.handle(read_tools=...)."""
    return {TOOL_FILE: lambda a: read_file(str(a.get("path", "")), ctx_paths),
            TOOL_CMD: lambda a: run_cmd(str(a.get("name", "")), str(a.get("args", "") or ""), runner=runner),
            TOOL_URL: lambda a: probe_url(str(a.get("url", "")), opener=opener)}
