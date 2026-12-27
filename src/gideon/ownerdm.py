# -*- coding: utf-8 -*-
"""Entry point for "DM the owner for me": called by shared components (dev-harness / account pool host / local_llm). Manual: docs/design/owner-dm.md.

A retired company chat meant shared components' reminders to the owner go out through Gideon. This is only a thin shell over the executor, ⛔ no separate send channel:
- `send`  → executor `notify.owner_push` (only categories marked verbatim in `config/notify.toml`: body as is, no plain-language rewrite, DM from the system bot,
  command lines checked by read-back by id); 24h dedup on title+body, request_id idempotency and dev-session dry-run are the capability's own.
- `decide` → executor `notify.owner_decide` (decision card; pressing "do" = queue that Gideon backlog item for auto dispatch, see `ownerdecide.py`).
- `status` → read a decision's state (whether they pressed, what, execution result).
- `serve` → HTTP receiver for the pool registry's `gideon` channel (POST /notify → same path as `send`).

The body comes from stdin or `--body-file` (⛔ not argv: alert bodies are long, with quotes and commands; k=v joining is unreliable). One line of JSON on stdout; exit codes:
0 = delivered (read back) / 1 = definitely not sent (retry allowed, with a new request_id) / 3 = outcome unknown (⛔ do not retry, may have been delivered) / 2 = usage / configuration error.
Each call appends a line to `<state dir>/owner-dm/sent.jsonl` (source, category, title, request_id, result; no body).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

RC_OK, RC_FAILED, RC_USAGE, RC_UNKNOWN = 0, 1, 2, 3
SOURCE_MAX = 40
TITLE_MAX = 120


def log_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "owner-dm" / "sent.jsonl"


def verbatim_categories(table=None) -> list[str]:
    from . import notifycat
    t = table or notifycat.load()
    return sorted(c.id for c in t.categories.values() if c.verbatim and c.id.startswith("shared."))   # other verbatim categories (doctor.family) ⛔ not relayed


def title_from(body: str) -> str:
    """No title given: take the first non-empty body line (Markdown heading marks / bold asterisks removed), cut to TITLE_MAX.
    Scrub URL `#` fragments / `#k=` keys first (stripping # would turn `#k=<key>` into an unrecognizable `k=<key>`, and the title reaches Bark / logs)."""
    from .notifyflow import scrub_fragments
    for ln in scrub_fragments(body or "").split("\n"):
        t = ln.strip().lstrip("#").strip().strip("*").strip()
        if t and not t.startswith(("```", "~~~")):
            return t[:TITLE_MAX]
    return ""


def _call(execute, cap: str, params: dict, rid: str):
    """→ (exit code, JSON). If the executor itself raised (broken receipt DB etc.) we do not know whether it was sent: report outcome unknown (⛔ no retry by the caller)."""
    try:
        return summarize((execute or _run)(cap, params, rid))
    except Exception as e:
        return RC_UNKNOWN, {"ok": False, "status": "unknown", "request_id": rid, "message_id": "", "message_ids": [],
                            "deduped": False, "replayed": False, "error": f"executor error {type(e).__name__}: {str(e)[:200]}"}


def _read_body(a) -> str:
    if a.body_file:
        return Path(a.body_file).expanduser().read_text("utf-8")
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    return sys.stdin.read()


def _body_or_none(a) -> str | None:
    try:
        body = _read_body(a)
    except (OSError, UnicodeDecodeError):
        return None
    return body if body.strip() else None


def _rid(a, prefix: str, body: str) -> str:
    """Use the caller's if given (retrying the same item with the same id = executor idempotency, ⛔ never sent twice); otherwise source + content hash + random tail."""
    if a.request_id:
        return a.request_id
    return f"{prefix}:{a.source}:{hashlib.sha256(body.encode()).hexdigest()[:12]}:{uuid.uuid4().hex[:8]}"


def summarize(out) -> tuple[int, dict]:
    """Executor Outcome → (exit code, JSON for the caller)."""
    rec = out.receipt
    res = (rec.result if rec and isinstance(rec.result, dict) else {}) or {}
    ver = (rec.verify if rec and isinstance(rec.verify, dict) else {}) or {}
    mids = [d.get("message_id") for d in (res.get("deliveries") or []) if isinstance(d, dict) and d.get("message_id")] \
        or list(res.get("message_ids") or []) or ([res["message_id"]] if res.get("message_id") else [])
    j = {"ok": out.status == "succeeded", "status": out.status, "request_id": rec.request_id if rec else "",
         "message_id": mids[0] if mids else "", "message_ids": mids, "deduped": bool(res.get("deduped")),
         "replayed": bool(rec and rec.replayed)}
    for k in ("ask_id", "backlog", "on_do", "existing", "dedup_of"):
        if k in res:
            j[k] = res[k]
    if "bark-fallback" in (res.get("channel"), res.get("dedup_channel")):   # Feishu did not send, went to server's self-hosted Bark (also carried on a dedup hit)
        j["channel"] = "bark-fallback"
        j["feishu_error"] = str(res.get("feishu_error") or "")[:200]
    if ver.get("readback"):
        j["readback"] = ver["readback"]
    if out.message or (rec and rec.error):
        j["error"] = (out.message or rec.error)[:500]
    rc = {"succeeded": RC_OK, "unknown": RC_UNKNOWN, "running": RC_UNKNOWN}.get(out.status, RC_FAILED)
    if out.status == "succeeded" and res.get("deduped") and res.get("dedup_status") != "succeeded":
        # the message that suppressed this one was never confirmed delivered (unknown / still running): ⛔ do not report delivered; report unknown per its state
        rc, j["ok"], j["status"] = RC_UNKNOWN, False, "unknown"
        j["error"] = f"the same message was already sent within 24h, but that result was {res.get('dedup_status') or 'unknown'}, delivery unconfirmed (original request {res.get('dedup_of', '')}), ⛔ do not retry"
    if out.status == "rejected" or out.missing or out.invalid:
        rc = RC_USAGE
    return rc, j


def _safe_title(title: str) -> str:
    """Title for the ledger: without --title it is the body's first line, possibly a session page URL with a `#k=` key → scrub the part after # in URLs."""
    from .notifyflow import scrub_fragments
    return scrub_fragments(title)[:80]


#: text markers of the Bark fallback (all from `notifyflow.fallback` / `finish`): definitely not accepted / no response (maybe accepted) / accepted
_BARK_FAILED = "Bark fallback was not accepted either"
_BARK_UNSURE = ("Bark fallback got no response", "Bark fallback failed")


def _log_fields(j: dict) -> dict:
    """Result fields on every ledger entry: which path (bark-fallback = Feishu did not send, pushed via Bark) and the error.
    ⛔ Feishu failing to send and the Bark fallback not delivering either must reach the local log + stderr, never dropped silently.
    A dev-session dry-run error echoes the body (with key URLs) → not recorded; other errors have URL key fragments scrubbed, then cut."""
    out = {"channel": j.get("channel", "")}
    err = str(j.get("error") or "")
    if err.startswith("dry-run") or not any(m in err for m in (_BARK_FAILED, *_BARK_UNSURE, "Bark fallback accepted")):
        return out
    from .notifyflow import scrub_fragments
    out["error"] = scrub_fragments(err)[:200]
    if _BARK_FAILED in err:
        print(f"gideon-owner-dm: neither Feishu nor the Bark fallback delivered: {out['error']}", file=sys.stderr, flush=True)
    elif any(m in err for m in _BARK_UNSURE):       # no response = Bark may have accepted it; ⛔ do not report definitely undelivered
        print(f"gideon-owner-dm: Feishu could not send, Bark fallback delivery unconfirmed: {out['error']}", file=sys.stderr, flush=True)
    return out


def _log(entry: dict) -> None:
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass      # a ledger failure does not affect the send that already happened


def _executor():
    from .config import registry
    from .core.executor import Executor
    from .core.store import Store
    ex = Executor(registry(), Store())
    ex.recover()
    return ex


def _emit(rc: int, j: dict) -> int:
    print(json.dumps(j, ensure_ascii=False))
    return rc


def cmd_send(a, *, execute=None) -> int:
    from . import notifycat
    try:
        table = notifycat.load()
    except notifycat.NotifyConfigError as e:
        return _emit(RC_USAGE, {"ok": False, "status": "rejected", "error": str(e)[:300]})
    ok_cats = verbatim_categories(table)
    if a.category not in ok_cats:
        return _emit(RC_USAGE, {"ok": False, "status": "rejected",
                                "error": f"category {a.category!r} is not a relay category; available: {ok_cats} (those with verbatim = true in config/notify.toml)"})
    body = _body_or_none(a)
    if body is None:
        return _emit(RC_USAGE, {"ok": False, "status": "rejected", "error": "body is empty or unreadable (give it on stdin or --body-file)"})
    title = (a.title or title_from(body)).strip()[:TITLE_MAX]
    params = {"title": title, "body": body, "category": a.category, "service": a.source}
    if a.evidence:
        params["evidence"] = a.evidence
    if a.force:
        params["force"] = True
    if a.real:
        params["real"] = True
    rid = _rid(a, "owner-dm", body)
    if a.dry_run:
        pv = preview(table.categories[a.category], table, title, body, a.source, rid)
        return _emit(RC_OK if pv["ok"] else RC_USAGE, pv)
    rc, j = _call(execute, "notify.owner_push", params, rid)
    _log({"ts": int(time.time()), "cmd": "send", "source": a.source, "category": a.category, "title": _safe_title(title),
          "request_id": j["request_id"], "status": j["status"], "message_id": j["message_id"], "deduped": j["deduped"],
          **_log_fields(j)})
    return _emit(rc, j)


def preview(cat, table, title: str, body: str, source: str, rid: str) -> dict:
    """--dry-run: send nothing, only build the card and check the recipient resolves (for cross-machine self-test; ⛔ no executor, no dedup / session quota used)."""
    from . import lark_cards, notifyfeishu as NF
    from .config import registry
    try:
        tg = NF.targets_for(cat, table.bots[cat.bot], registry(), only=("alex",))
        to = f"{cat.bot}:{tg[0].id_type}"
    except NF.NotifyBefore as e:
        return {"ok": False, "status": "dry-run", "error": str(e)[:300]}
    card = lark_cards.verbatim_card(title, body, service=source)
    return {"ok": True, "status": "dry-run", "request_id": rid, "to": to, "category": cat.id, "title": title,
            "command_lines": len(NF.command_lines(body)), "card_bytes": len(json.dumps(card, ensure_ascii=False))}


def _run(cap: str, params: dict, rid: str):
    return _executor().execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)


def cmd_decide(a, *, execute=None) -> int:
    body = _body_or_none(a)
    if body is None:
        return _emit(RC_USAGE, {"ok": False, "status": "rejected", "error": "body is empty or unreadable (give it on stdin or --body-file)"})
    title = (a.title or title_from(body)).strip()[:TITLE_MAX]
    params = {"backlog": a.backlog, "title": title, "body": body, "source": a.source, "on_do": a.on_do}
    if a.real:
        params["real"] = True
    rid = _rid(a, "owner-decide", body)
    rc, j = _call(execute, "notify.owner_decide", params, rid)
    _log({"ts": int(time.time()), "cmd": "decide", "source": a.source, "backlog": a.backlog, "title": title[:80],
          "request_id": j["request_id"], "status": j["status"], "message_id": j["message_id"], "ask_id": j.get("ask_id", "")})
    return _emit(rc, j)


def cmd_status(a) -> int:
    from . import ownerdecide as OD
    try:
        rec = OD.status(a.ask)              # read the decision graph thread snapshot (NAS PG)
    except Exception as e:  # deliberately broad catch — DB unreachable / invalid id: unreadable
        return _emit(RC_FAILED, {"ok": False, "error": f"cannot read the decision: {type(e).__name__}"})
    if not rec:
        return _emit(RC_USAGE, {"ok": False, "error": f"no decision {a.ask}"})
    keep = ("state", "choice", "backlog", "on_do", "source", "title", "message_id", "created", "result")
    return _emit(RC_OK, {"ok": True, "ask_id": a.ask, **{k: rec[k] for k in keep if k in rec}})


# ───────────────────────── HTTP receiver for the pool's gideon channel ─────────────────────────
# Pool registry notify.channels.gideon = {"type": "gideon", "url": "http://<bind>:<port>/notify", "token_file": …}: the pool POSTs JSON
# {source, event, route, title, text, machine, at} with `Authorization: Bearer <token>`; a 2xx whose JSON has no code≠200 = delivered for the pool.
# Received items take the same path as `send` (verbatim category, executor idempotency + read-back), ⛔ no separate send channel. A body may carry a phone re-auth session URL with a key:
# ⛔ not logged (sent.jsonl records only source / event / title / result). Manual: docs/design/owner-dm.md, section on the pool gideon channel.
POOL_ROUTE_CATEGORY = {"alert": "shared.accounts.alert", "guide": "shared.accounts.alert",
                       "digest": "shared.accounts.notice", "info": "shared.accounts.notice"}
POOL_BODY_MAX = 256 * 1024
DEFAULT_TOKEN_FILE = "~/.config/model-accounts/gideon.token"
REQUEST_TIMEOUT_S = 15
#: result → HTTP code: delivered 200; unknown 202 (the pool treats 2xx as delivered, ⛔ no resend — may have arrived); definitely not sent 502 (the pool retries); usage 400.
HTTP_OF_RC = {RC_OK: 200, RC_UNKNOWN: 202, RC_FAILED: 502, RC_USAGE: 400}


def pool_notify(doc, *, execute=None) -> tuple[int, dict]:
    """Pool notify request body → (HTTP code, response JSON). Pure dispatch: validate → `notify.owner_push` (verbatim category) → map by exit code."""
    if not isinstance(doc, dict):
        return 400, {"ok": False, "error": "the request body must be a JSON object"}
    text = doc.get("text")
    if not isinstance(text, str) or not text.strip():
        return 400, {"ok": False, "error": "text is empty"}
    route = str(doc.get("route") or "")
    category = POOL_ROUTE_CATEGORY.get(route, "shared.accounts.notice")
    machine = str(doc.get("machine") or "?")[:20]
    event = str(doc.get("event") or "")[:60]
    title = (str(doc.get("title") or "").strip() or title_from(text))[:TITLE_MAX]
    source = (f"{str(doc.get('source') or 'model-accounts')[:20]}/{machine}")[:SOURCE_MAX]
    h = hashlib.sha256("\0".join([event, title, text, str(doc.get("at") or "")]).encode()).hexdigest()[:16]
    rid = f"pool-notify:{machine}:{event or route or 'event'}:{h}"
    params = {"title": title, "body": text, "category": category, "service": source}
    rc, j = _call(execute, "notify.owner_push", params, rid)
    _log({"ts": int(time.time()), "cmd": "pool-notify", "source": source, "category": category, "event": event,
          # without a pool title it comes from the body's first line, maybe a URL with a `#k=` key ⇒ not recorded
          "route": route, "title": title[:80] if str(doc.get("title") or "").strip() else "(first body line, not recorded)", "request_id": j["request_id"], "status": j["status"],
          "message_id": j["message_id"], "deduped": j["deduped"], **_log_fields(j)})
    return HTTP_OF_RC.get(rc, 502), {k: j[k] for k in ("ok", "status", "request_id", "message_id", "deduped", "channel") if k in j} \
        | ({"error": j["error"][:200]} if j.get("error") else {})


def _token(path: str) -> str:
    try:
        return Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def make_handler(token_file: str, *, execute=None):
    """HTTP handler class (token read fresh each time: rotation needs no restart; unreadable / empty file = always 401, ⛔ never let through)."""
    import hmac
    from http.server import BaseHTTPRequestHandler

    class H(BaseHTTPRequestHandler):
        server_version = "gideon-owner-dm"
        timeout = REQUEST_TIMEOUT_S             # slow connections / half requests must not hold a thread forever

        def log_message(self, fmt, *args):      # ⛔ the default access log goes to stderr (pm2 log); keep only method and code
            pass

        def _send(self, code: int, j: dict) -> None:
            raw = json.dumps(j, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._send(404 if self.path != "/healthz" else 200, {"ok": self.path == "/healthz"})

        def do_POST(self):
            if self.path.split("?", 1)[0] != "/notify":
                return self._send(404, {"ok": False, "error": "only POST /notify"})
            want = _token(token_file)
            got = str(self.headers.get("Authorization") or "")
            if not want or not got.startswith("Bearer ") or not hmac.compare_digest(got[7:].strip(), want):
                return self._send(401, {"ok": False, "error": "bad token"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= POOL_BODY_MAX:
                return self._send(413 if n > POOL_BODY_MAX else 400, {"ok": False, "error": "bad request body length"})
            try:
                doc = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"ok": False, "error": "request body is not JSON"})
            code, j = pool_notify(doc, execute=execute)
            self._send(code, j)

    return H


def unsafe_bind(bind: str) -> bool:
    """⛔ Never listen on all addresses (give a concrete tailnet / LAN / loopback address). Judged by the resolved address (`0`, `0x0` etc. are wildcards too);
    unresolvable counts as unsafe too."""
    import ipaddress
    import socket
    b = bind.strip().strip("[]")
    if b in ("", "*"):
        return True
    try:
        infos = socket.getaddrinfo(b, None, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
    except (socket.gaierror, UnicodeError):
        return True
    return any(ipaddress.ip_address(i[4][0].split("%", 1)[0]).is_unspecified for i in infos)


def cmd_serve(a) -> int:
    from http.server import ThreadingHTTPServer
    if unsafe_bind(a.bind):
        return _emit(RC_USAGE, {"ok": False, "error": f"--bind needs a concrete address (tailnet / LAN / 127.0.0.1), ⛔ not {a.bind!r}"})
    if not _token(a.token_file):
        return _emit(RC_USAGE, {"ok": False, "error": f"token file {a.token_file} is unreadable or empty"})
    srv = ThreadingHTTPServer((a.bind, a.port), make_handler(a.token_file))
    print(json.dumps({"ok": True, "listening": f"http://{a.bind}:{a.port}/notify"}), flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return RC_OK


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gideon-owner-dm", description="DM the owner for shared components (Gideon system bot); see docs/design/owner-dm.md")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--source", required=True, help="caller (dev-harness / model-accounts / local_llm …), written into the message header")
        p.add_argument("--title", default="", help="title; default is the first body line")
        p.add_argument("--body-file", default="", help="body file; default reads stdin")
        p.add_argument("--request-id", default="", help="idempotency key: reuse it when retrying the same message (never sent twice)")
        p.add_argument("--real", action="store_true", help="really send from a dev session (once per session); production callers do not need it")

    p = sub.add_parser("send", help="DM the owner verbatim (Markdown / command blocks unchanged)")
    common(p)
    p.add_argument("--category", required=True, help="relay category (a verbatim category in config/notify.toml)")
    p.add_argument("--evidence", default="", help="where the evidence is (log path / command)")
    p.add_argument("--force", action="store_true", help="resend even if the same title+body was sent within 24h (recorded)")
    p.add_argument("--dry-run", action="store_true", help="do not send; only check category / recipient / build the card")
    p = sub.add_parser("decide", help='send a "do / don\'t" decision card; "do" = queue the Gideon backlog item for auto dispatch')
    common(p)
    p.add_argument("--backlog", required=True, help="Gideon backlog id to decide on (create it first with gideon-dev backlog add)")
    p.add_argument("--on-do", default="queue", choices=("queue", "note"), help="queue = queue for auto dispatch (default); note = only record it")
    p = sub.add_parser("status", help="show a decision's state")
    p.add_argument("--ask", required=True, help="ask_id returned by decide")
    sub.add_parser("categories", help="list available relay categories")
    p = sub.add_parser("serve", help="HTTP receiver for the pool gideon channel (POST /notify, Bearer token; resident on server)")
    p.add_argument("--bind", required=True, help="listen address (tailnet / LAN; ⛔ not 0.0.0.0)")
    p.add_argument("--port", type=int, default=8780)
    p.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help="Bearer token file (600; same file as the gideon channel token_file in the pool registry)")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return RC_USAGE if e.code else RC_OK
    if getattr(a, "source", None) is not None:
        a.source = a.source.strip()[:SOURCE_MAX]
        if not a.source:
            return _emit(RC_USAGE, {"ok": False, "status": "rejected", "error": "--source must not be empty"})
    if a.cmd == "send":
        return cmd_send(a)
    if a.cmd == "decide":
        return cmd_decide(a)
    if a.cmd == "status":
        return cmd_status(a)
    if a.cmd == "serve":
        return cmd_serve(a)
    return _emit(RC_OK, {"ok": True, "categories": verbatim_categories()})


if __name__ == "__main__":
    sys.exit(main())
