# -*- coding: utf-8 -*-
"""HTTP read / write API of the model panel for HA. Doc: docs/design/model-panel-api.md.

Runs on server, listens on the LAN address only (⛔ reverse proxy to the public internet). Thin shell: read = `modelpanel.build` + the list stored in the DB; write = the same
`ModelPrefs.set_order` / `modelcatalog.set_model` / `undo` as the CLI (checks, audit trail and read-back live there); this module only authenticates and reads back.

- everyone needs `Authorization: Bearer <key>` (present on HA and server; file re-read each time), else 401 without even saying whether the path exists.
- changes also need `user_id` = Alex's HA user id (the ha_user principal in `config/actors.toml`), others get 403.
- responses carry selected fields only and error text is redacted; ⛔ credentials or raw exceptions sent out.
Response `message` texts are shown on Alex's HA model panel, so they are Chinese by design.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as C
from . import secretstore as SS
from .agents import modelcatalog as MC
from .agents import modelpanel as PN
from .agents import modelprefs as MP
from .agents import modeltiers as MT
from .agents.creds import scrub
from .core.identity import IdentityError, actor_for_principal
from .ownerdm import unsafe_bind

LOG = logging.getLogger(__name__)
SECRET_NAME = "model-panel.token"
ACTOR = "alex-ha"                     # "who" in the audit trail (stored in the DB as alex-ha@server)
BODY_MAX = 8 * 1024
MAX_CONNECTIONS = 16                   # concurrent connection cap: one HA panel never needs this many, extras are dropped
REQUEST_TIMEOUT_S = 15
CATALOG_KEYS = ("id", "label", "efforts", "vision", "context")
REJECTED = (MP.PrefError, MT.ModelTierError)      # their two *Unknown subclasses are reported as "unknown"


class Bad(Exception):
    """The request itself is wrong (missing parameter / wrong type): nothing was done."""


class Unread(Exception):
    """The current value cannot be read back (only cache / default available)."""


def token_path() -> Path:
    return Path(SS.KNOWN[SECRET_NAME]).expanduser()


def _quiet(fn):
    """A failed notice after the change is already stored ⛔ must not report the change as unknown."""
    def call(*args):
        try:
            fn(*args)
        except Exception as e:  # broad catch on purpose: a notice error is only logged
            LOG.warning("change notice not sent: %s", type(e).__name__)
    return call


# ───────────────────────── read ─────────────────────────

def _catalog(cat: MC.Catalog, engine: str) -> dict:
    got = cat.get(engine, refresh=False)
    return {"fetched_at": got["fetched_at"], "note": scrub(got["note"]),
            "models": [{k: m.get(k) for k in CATALOG_KEYS} for m in MC.selectable(got["models"], engine)]}


def _on_panel(name: str) -> bool:
    """Cloud tier names visible on the panel (the local model and other tiers are not changeable through the API)."""
    engine, _, purpose = name.partition(".")
    return engine in MC.ENGINES and purpose in MC.NEEDS


def _undoable(key: str) -> bool:
    return key.startswith(MP.ORDER_PREFIX) or _on_panel(key)


def _undo(prefs: MP.ModelPrefs) -> dict | None:
    """For the undo button: the latest change still undoable (not on the panel → no button). `w` is the internal mark for write read-back, not sent out."""
    last = prefs.last_change()
    if not last or not _undoable(str(last["key"])):
        return None
    full = next((h for h in prefs.history(50) if h["id"] == last["id"]), last)
    out = {**full}
    for k in ("old", "new"):
        if isinstance(out.get(k), dict):
            out[k] = {x: y for x, y in out[k].items() if x != "w"}
    return out


def read_view(prefs: MP.ModelPrefs | None = None) -> dict:
    """Whole panel content. `live` = order and models were both just read from the DB; False means cache / default, ⛔ show as current."""
    prefs = prefs or MP.ModelPrefs()
    view = PN.build(prefs=prefs)
    live = prefs.source == "db" and prefs.tiers.source == "db"
    cat = MC.Catalog(prefs)
    catalogs = {e: _catalog(cat, e) for e in MC.ENGINES} if live else {}
    for level in view["levels"]:
        for row in level["engines"]:
            engine, purpose = row["tier"].split(".", 1)
            row["choices"] = MC.choices(catalogs.get(engine, {}).get("models", []), engine, purpose)
    undo = None
    if live:
        try:
            undo = _undo(prefs)
        except Exception as e:  # broad catch on purpose: an unreadable undo button must not break the page
            LOG.warning("cannot read the latest change: %s", type(e).__name__)
    return {"ok": True, "status": "ok", "live": live, "read_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **view, "catalogs": catalogs, "undo": undo}


def _read_level(level: str) -> dict:
    prefs = MP.ModelPrefs()
    view = PN.build(prefs=prefs)
    if prefs.source != "db" or prefs.tiers.source != "db":
        raise Unread
    row = next(x for x in view["levels"] if x["id"] == level)
    stored = prefs.orders().get(level)
    if prefs.source != "db":
        raise Unread
    return {**{k: row[k] for k in ("id", "label", "source", "engines")}, "stored": list(stored) if stored else None}


def _read_tier(name: str) -> dict:
    tiers = MP.ModelPrefs().tiers
    table = tiers.table()
    if tiers.source != "db":
        raise Unread
    t = table.get(name)
    return {"name": name, "model": t.model if t else "", "effort": t.effort if t else ""}


# ───────────────────────── write ─────────────────────────

def _str(doc: dict, key: str, *, required: bool = True) -> str:
    v = doc.get(key)
    if v is None or v == "":
        if required:
            raise Bad(f"缺 {key}")
        return ""
    if not isinstance(v, str):
        raise Bad(f"{key} 要是文字")
    return v.strip()


def _level(doc: dict) -> str:
    level = _str(doc, "level")
    if level not in MP.LEVELS:
        MP.check_order(level, ())               # raises "no such level"
    return level


def _tier_name(doc: dict) -> str:
    """Only cloud tier names visible on the panel (⛔ inventing tiers or changing the local model through the API)."""
    name = _str(doc, "name")
    if not _on_panel(name):
        raise MP.PrefError(f"面板上没有这一项:{name!r}(形如 codex.default;本地模型不在这里改)")
    return name


def _order_result(level: str, old, new) -> dict:
    new = list(new) if new else None
    return {"changed": (list(old) if old else None) != new, "old": list(old) if old else None, "new": new,
            "readback": lambda: _read_level(level), "expect": lambda got: got["stored"] == new}


def _tier_result(name: str, old, new) -> dict:
    return {"changed": old != new, "old": old.as_dict() if old else None,
            "new": new.as_dict(), "readback": lambda: _read_tier(name),
            "expect": lambda got: (got["model"], got["effort"]) == (new.model, new.effort)}


def op_order(doc: dict) -> dict:
    level = _level(doc)
    engines = doc.get("engines")
    if isinstance(engines, str):
        engines = [x for x in engines.split(",") if x.strip()]
    if not isinstance(engines, list) or not all(isinstance(x, str) for x in engines):
        raise Bad("engines 要是名字列表(或逗号分隔);恢复默认用 /models/reset")
    old, new = MP.ModelPrefs().set_order(level, engines, actor=ACTOR, notify=_quiet(MP._notify_order))
    return _order_result(level, old, new)


def op_reset(doc: dict) -> dict:
    """Restore default: only orders have one (`level`). Models exist only in the DB, so `name` is always rejected."""
    if bool(doc.get("level")) == bool(doc.get("name")):
        raise Bad("level(顺序)和 name(模型)给且只给一个")
    if doc.get("name"):
        raise MP.PrefError("模型没有「默认值」可恢复(只有群晖这一份):直接选要用的模型,或撤回上一次改动")
    level = _level(doc)
    old, new = MP.ModelPrefs().set_order(level, None, actor=ACTOR, notify=_quiet(MP._notify_order))
    return _order_result(level, old, new)


def op_set(doc: dict) -> dict:
    name = _tier_name(doc)
    model, effort = _str(doc, "model", required=False), _str(doc, "effort", required=False)
    old, new = MC.set_model(name, model=model or None, effort=effort or None, actor=ACTOR, notify=_quiet(MT._notify))
    return _tier_result(name, old, new)


def op_undo(doc: dict) -> dict:
    change = doc.get("id")
    if isinstance(change, str) and change.isdecimal():
        change = int(change)
    if type(change) is not int or change <= 0:
        raise Bad("缺 id(读接口 undo.id:要撤的那笔改动)")
    prefs = MP.ModelPrefs()
    last = prefs.last_change()
    if last and int(last["id"]) == change and not _undoable(str(last["key"])):
        raise MP.PrefError(f"最近一次改的是面板以外的项({last['key']}),在命令行撤")
    got = prefs.undo(actor=ACTOR, expect_id=change, notify=_quiet(MP._notify_order),
                               notify_tier=_quiet(MT._notify))
    key = got["key"]
    base = {"changed": True, "key": key, "old": got["old"], "new": got["new"]}
    if key.startswith(MP.ORDER_PREFIX):
        return {**base, "readback": lambda: _read_level(key[len(MP.ORDER_PREFIX):]),
                "expect": lambda now: now["stored"] == got["new"]}
    return {**base, "readback": lambda: _read_tier(key),
            "expect": lambda now: (now["model"], now["effort"]) == (got["new"]["model"], got["new"]["effort"])}


def op_catalog(doc: dict) -> dict:
    """Fetch each vendor's list now and store it (panel refresh button); a vendor that fails keeps the old one, `refreshed` = false with the reason."""
    cat = MC.Catalog()
    got = {e: cat.get(e) for e in MC.ENGINES}
    fresh = [e for e in MC.ENGINES if got[e]["models"] and not got[e]["note"]]       # empty note = fetched now and stored
    if not fresh:
        if any(got[e]["note"].startswith(MC.NOT_STORED) for e in MC.ENGINES):
            raise MP.PrefUnknown("清单写库结果不明")
        raise MP.PrefError("清单一家都没刷新成:" + ";".join(f"{e} {got[e]['note']}" for e in MC.ENGINES))

    def readback() -> dict:
        out = {}
        for engine in MC.ENGINES:
            snap = cat.snapshot(engine)
            if snap is None and engine in fresh:
                raise Unread
            out[engine] = {"refreshed": engine in fresh, "note": scrub(got[engine]["note"]),
                           "fetched_at": snap["fetched_at"] if snap else "", "count": len(snap["models"]) if snap else 0}
        return out
    return {"changed": True, "readback": readback}


WRITES = {"/models/order": op_order, "/models/reset": op_reset, "/models/set": op_set,
          "/models/undo": op_undo, "/models/catalog": op_catalog}


def is_owner(user_id, reg=None) -> bool:
    if not isinstance(user_id, str) or not user_id:
        return False
    try:
        return actor_for_principal(reg or C.load(), "ha_user", user_id).role == "owner"
    except IdentityError:
        return False


def _fail(code: int, status: str, error: str) -> tuple[int, dict]:
    return code, {"ok": False, "status": status, "error": scrub(error)[:500]}


def write(path: str, doc) -> tuple[int, dict]:
    """Change request → (HTTP code, response). 200 = written and read back; 409 = not allowed (not written); 502 = unknown, read first."""
    if not isinstance(doc, dict):
        return _fail(400, "bad_request", "请求体要是 JSON 对象")
    if not is_owner(doc.get("user_id")):
        return _fail(403, "forbidden", "只认 Alex 的 HA 账号,这次没改")
    unknown = "结果不明({}):先读一次面板看现在是什么,⛔ 直接重试"
    try:
        out = WRITES[path](doc)
    except Bad as e:
        return _fail(400, "bad_request", str(e))
    except (MT.ModelTierUnknown, MP.PrefUnknown):
        LOG.warning("%s commit result unknown", path)
        return _fail(502, "unknown", unknown.format("提交后没读到记录"))
    except REJECTED as e:
        return _fail(409, "rejected", str(e))
    except Exception as e:  # broad catch on purpose: any error mid-write is reported as unknown
        LOG.warning("%s failed: %s", path, type(e).__name__)
        return _fail(502, "unknown", unknown.format(type(e).__name__))
    read, expect = out.pop("readback"), out.pop("expect", None)
    try:
        out["readback"] = read()
        if expect:                  # someone changed it again between commit and read-back: the write succeeded, but readback is the current value
            out["superseded"] = not expect(out["readback"])
    except Exception as e:  # broad catch on purpose: already written, can't read back ⛔ report success
        LOG.warning("%s read-back failed: %s", path, type(e).__name__)
        return _fail(502, "unknown", unknown.format("改动已提交,现值读不回来"))
    return 200, {"ok": True, "status": "ok", **out}


# ───────────────────────── HTTP ─────────────────────────

def make_handler(token_file: Path):
    class H(BaseHTTPRequestHandler):
        server_version = "gideon-model-api"
        sys_version = ""
        timeout = REQUEST_TIMEOUT_S

        def log_message(self, fmt, *args):      # ⛔ default access log includes the raw request line
            pass

        def _send(self, code: int, j: dict) -> None:
            raw = json.dumps(j, ensure_ascii=False).encode("utf-8", "replace")     # lone surrogates from the request can end up in error text
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)
            if self.command == "POST":
                print(f"POST {self.path[:40]!r} → {code} {j.get('status', '')}", file=sys.stderr, flush=True)

        def _authorized(self) -> bool:
            try:
                want = SS.read_value(token_file)
            except (SS.SecretError, UnicodeDecodeError):
                return False
            got = str(self.headers.get("Authorization") or "")
            return got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip().encode(), want.encode())

        def _handle(self) -> None:
            if not self._authorized():
                return self._send(*_fail(401, "unauthorized", "未授权"))
            if self.command == "GET" and self.path == "/models":
                try:
                    return self._send(200, read_view())
                except Exception as e:  # broad catch on purpose: if unreadable, say so
                    LOG.warning("panel read failed: %s", type(e).__name__)
                    return self._send(*_fail(503, "unavailable", f"读不到({type(e).__name__})"))
            if self.command != "POST" or self.path not in WRITES:
                return self._send(*_fail(404, "not_found", "没有这个接口"))
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= BODY_MAX:
                return self._send(*_fail(413 if n > BODY_MAX else 400, "bad_request", "请求体长度不对"))
            body = self.rfile.read(n)
            if len(body) != n:                  # client dropped early: ⛔ executing half a body as a request
                return self._send(*_fail(400, "bad_request", "请求体没收全"))
            try:
                doc = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, RecursionError):
                return self._send(*_fail(400, "bad_request", "请求体不是 JSON"))
            self._send(*write(self.path, doc))

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    return H


class Server(ThreadingHTTPServer):
    """Accept registered source addresses only (HA and server itself): other machines are dropped on connect without a thread, so a copied key is useless and slow connections can't take threads."""
    daemon_threads = True

    def __init__(self, address, handler, allow):
        self.allow = frozenset(allow)
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def verify_request(self, request, client_address) -> bool:
        return client_address[0] in self.allow


# ───────────────────────── CLI ─────────────────────────

def ensure_token(store: SS.SecretStore, dest: Path, *, rotate: bool = False) -> str:
    """Key: if the DB has one, write it to a local 600 file; otherwise (or on rotate) generate and store it in the DB first. → 'kept' / 'created'. ⛔ value never printed."""
    if rotate:
        store.put(SECRET_NAME, secrets.token_urlsafe(32))
        made = True
    else:
        made = not store.digest(SECRET_NAME) and store.create(SECRET_NAME, secrets.token_urlsafe(32))
    store.get_to_file(SECRET_NAME, dest)
    return "created" if made else "kept"


def _store() -> SS.SecretStore:
    pg, schema, host = MP.ModelPrefs().require_db()
    return SS.SecretStore(pg, schema, host)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gideon-model-api", description="model panel API for HA; see docs/design/model-panel-api.md")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the service (long-running)")
    s.add_argument("--bind", required=True, help="LAN address, ⛔ 0.0.0.0")
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--allow", action="append", required=True, help="source address allowed to connect (repeatable)")
    s.add_argument("--token-file", default="", help="default ~/.config/gideon/model-panel.token")
    t = sub.add_parser("token", help="prepare the key (DB → local 600 file; generated if missing)")
    t.add_argument("--rotate", action="store_true", help="make a new one (HA's copy must be updated too)")
    a = ap.parse_args(argv)
    if a.cmd == "token":
        try:
            got = ensure_token(_store(), token_path(), rotate=a.rotate)
        except (SS.SecretError, MP.PrefError) as e:
            print(f"key not prepared: {e}", file=sys.stderr)
            return 1
        print(f"key {'newly generated' if got == 'created' else 'reused from the DB'}, local {token_path()} (600)")
        return 0
    if unsafe_bind(a.bind):
        print(f"--bind needs a specific LAN / loopback address, ⛔ {a.bind!r} not allowed", file=sys.stderr)
        return 2
    token_file = Path(a.token_file).expanduser() if a.token_file else token_path()
    try:
        SS.read_value(token_file)
    except SS.SecretError as e:
        print(f"cannot start: {e} (prepare the key first, see docs/design/model-panel-api.md)", file=sys.stderr)
        return 2
    srv = Server((a.bind, a.port), make_handler(token_file), a.allow)
    print(f"listening http://{a.bind}:{a.port}/models", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
