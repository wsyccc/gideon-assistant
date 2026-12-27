# -*- coding: utf-8 -*-
"""`gideon demo` and `gideon setup`: try Gideon without any device, then point it at your own Home Assistant.

The demo starts a small pretend Home Assistant on 127.0.0.1 and sends real capability calls through the real executor, the real
connector and the real node scripts. Only the house is pretend. Everything it writes lives in a temporary directory."""
from __future__ import annotations

import contextlib
import dataclasses
import getpass
import itertools
import json
import os
import secrets
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import site as SITE

HOUSE = {
    "climate.living_room": ("heat", {"friendly_name": "Living room thermostat", "current_temperature": 20.5, "temperature": 21}),
    "cover.living_room": ("closed", {"friendly_name": "Living room curtain", "device_class": "curtain"}),
    "sensor.bedroom_temperature": ("19.2", {"friendly_name": "Bedroom temperature", "device_class": "temperature", "unit_of_measurement": "°C"}),
    "light.kitchen": ("off", {"friendly_name": "Kitchen light"}),
    "person.alex": ("home", {"friendly_name": "Alex"}),
    "person.sam": ("not_home", {"friendly_name": "Sam"}),
}


class PretendHome:
    """The few Home Assistant endpoints the node scripts use. `calls` counts the service calls that arrived."""

    def __init__(self, port: int = 0):
        self.token, self.calls, self.lock = secrets.token_hex(16), [], threading.Lock()
        now = datetime.now(timezone.utc).isoformat()
        self.states = {e: {"entity_id": e, "state": s, "attributes": dict(a), "last_changed": now, "last_updated": now} for e, (s, a) in HOUSE.items()}
        home = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def reply(self, code: int, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_any(self, data: dict | None):
                if self.headers.get("Authorization") != "Bearer " + home.token:
                    return self.reply(401, {"message": "unauthorized"})
                with home.lock:
                    self.reply(*home.answer(self.path, data))

            def do_GET(self):
                self.handle_any(None)

            def do_POST(self):
                self.handle_any(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, path: str, data: dict | None) -> tuple[int, object]:
        if data is None:
            if path == "/api/states":
                return 200, list(self.states.values())
            s = self.states.get(path.removeprefix("/api/states/"))
            return (200, s) if s else (404, {"message": "Entity not found."})
        s = self.states.get(data.get("entity_id", ""))
        if s is None:
            return 404, {"message": "Entity not found."}
        self.calls.append(path)
        if path == "/api/services/climate/set_temperature":
            s["attributes"]["temperature"] = data["temperature"]
        elif path in ("/api/services/cover/open_cover", "/api/services/cover/close_cover"):
            s["state"] = "open" if path.endswith("open_cover") else "closed"
        else:
            return 400, {"message": "unknown service"}
        s["last_changed"] = s["last_updated"] = datetime.now(timezone.utc).isoformat()
        return 200, [s]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _private(p: Path, text: str) -> None:
    """Write a file only its owner can read (never briefly readable by others)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(text)


def site_text(login: str, name: str, url: str = "", token_file: str = "", climate: str = "", cover: str = "") -> str:
    q = lambda v: json.dumps(v, ensure_ascii=False)      # noqa: E731 — a JSON string is also a valid TOML string
    out = ["[owner]", f"login = {q(login)}", f"name = {q(name)}"]
    if url:
        out += ["", "[home_assistant]", f"url = {q(url)}", f"token_file = {q(token_file)}"]
        out += [f"{k} = {q(v)}" for k, v in (("climate", climate), ("cover", cover)) if v]
    text = "\n".join(out) + "\n"
    import tomllib
    SITE.parse(tomllib.loads(text))                      # never write a file that cannot be read back
    return text


@contextlib.contextmanager
def _env(**kv):
    old = {k: os.environ.get(k) for k in kv}
    os.environ.update(kv)
    try:
        yield
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _install(d: Path, home: PretendHome) -> Path:
    _private(d / "ha.token", home.token)
    p = d / "site.toml"
    _private(p, site_text(getpass.getuser(), "Jo", home.url, str(d / "ha.token"), "climate.living_room", "cover.living_room"))
    return p


def demo(serve: bool = False, port: int = 0, out=print) -> int:
    from . import config as C
    from .core.executor import Executor
    from .core.store import Store
    home = PretendHome(port)
    try:
        with tempfile.TemporaryDirectory(prefix="gideon-demo-") as tmp:
            site = _install(Path(tmp), home)
            if serve:
                out(f"A pretend home is running at {home.url} until you press Ctrl-C. In another terminal, in this directory:\n\n"
                    f"  export GIDEON_SITE={site} GIDEON_STATE_DIR={tmp}/state\n"
                    "  bin/gideon run ha.find_entities query=living\n"
                    "  bin/gideon run ha.climate_set temp_c=23 --request-id demo-1\n"
                    "  bin/gideon run ha.cover_set action=open --request-id demo-2\n"
                    "  bin/gideon receipts")
                with contextlib.suppress(KeyboardInterrupt):
                    threading.Event().wait()
                return 0
            with _env(GIDEON_SITE=str(site)):
                ex, me, ok, n = Executor(owner(C.load(), SITE.load()), Store(Path(tmp) / "receipts.db")), getpass.getuser(), [], itertools.count(1)

                def step(title: str, cap: str, params: dict, want: str, who: str = me, rid: str | None = None, show=lambda r: r):
                    r = ex.execute(cap, params, principal_kind="cli", principal_id=who, request_id=rid).as_dict()
                    ok.append(r["status"] == want)
                    out(f"\n{next(n)}. {title}\n   $ gideon run {cap} " + " ".join(f"{k}={v}" for k, v in params.items()) + (f" --request-id {rid}" if rid else ""))
                    out(f"   {r['status']}{'' if ok[-1] else '  <-- expected ' + want}: " + json.dumps(show(r), ensure_ascii=False)[:300])

                res, msg = (lambda r: (r.get("receipt") or {}).get("result", r)), (lambda r: r.get("message", r))
                step("Read: what is in the living room?", "ha.find_entities", {"query": "living"}, "succeeded",
                     show=res)
                step("Write: set the thermostat, then read it back from the house", "ha.climate_set", {"temp_c": 23}, "succeeded", rid="demo-1", show=res)
                before = len(home.calls)
                step("The same request again: the stored receipt comes back, the house is not touched twice", "ha.climate_set", {"temp_c": 23},
                     "succeeded", rid="demo-1", show=lambda r: {"service calls sent": len(home.calls) - before})
                ok.append(len(home.calls) == before)
                step("A value outside the allowed range never reaches the house", "ha.climate_set", {"temp_c": 40}, "needs_clarification", rid="demo-2", show=msg)
                step("Somebody who is not registered", "ha.climate_set", {"temp_c": 20}, "rejected", who="stranger", rid="demo-3", show=msg)
        out("\nEverything behaved as described." if all(ok) else "\nSome steps did not behave as described.")
        out("Next: `bin/gideon demo --serve` to try commands yourself, `bin/gideon setup --help` for your own Home Assistant (docs/dev/quickstart.md).")
        return 0 if all(ok) else 1
    finally:
        home.close()


def _get(url: str, token: str):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def setup(a, out=print) -> int:
    """Write site.toml (and gateway.toml for a model server). The Home Assistant address and token are tried first."""
    p = SITE.path()
    if p is None:
        out("GIDEON_SITE is empty: no place to write to", file=sys.stderr)
        return 2
    gw = p.parent / "gateway.toml"
    there = [str(x) for x, used in ((p, a.ha_url or not a.model_url), (gw, a.model_url)) if used and x.exists()]
    if there and not a.replace:
        out("already there: " + ", ".join(there) + " (add --replace to overwrite)", file=sys.stderr)
        return 2
    try:
        if a.ha_url or not a.model_url:
            url = SITE.check_url(a.ha_url) if a.ha_url else ""
            tf = str(Path(a.ha_token_file).expanduser().resolve()) if a.ha_token_file else ""
            text = site_text(getpass.getuser(), a.name or getpass.getuser(), url, tf, a.climate, a.cover)
            if url:
                if why := SITE.token_problem(tf):
                    raise SITE.SiteError(why)
                ids = {s["entity_id"] for s in _get(url + "/api/states", Path(tf).read_text(encoding="utf-8").strip())}
                out(f"Home Assistant answers: {len(ids)} entities")
                for k, v in (("climate", a.climate), ("cover", a.cover)):
                    have = sorted(i for i in ids if i.startswith(k + "."))
                    if v and v not in ids:
                        raise SITE.SiteError(f"there is no {v}; it has: {', '.join(have) or 'none'}")
                    if not v and have:
                        out(f"  no --{k} given, so {k} control stays off. Choose from: {', '.join(have[:12])}")
            _private(p, text)
            out(f"wrote {p}")
        if a.model_url:
            from .gateway.plainclient import PlainClient
            r = PlainClient(a.model_url, a.model).chat([{"role": "user", "content": "Reply with the word ready."}], purpose="setup",
                                                      max_tokens=2000, budget_s=120)
            if not r.ok:
                raise SITE.SiteError(f"the model server did not answer: {r.failure}/{r.stop_reason} {r.detail[:200]}")
            _private(gw, f'api = "openai"\nbase_url = {json.dumps(a.model_url)}\nmodel = {json.dumps(a.model)}\n')
            out(f"the model answers; wrote {gw}")
    except (SITE.SiteError, OSError, ValueError, urllib.error.URLError) as e:
        out(f"nothing more written: {e}", file=sys.stderr)
        return 1
    out('Try: bin/gideon run ha.find_entities query=temperature' + (' ; bin/gideon ask "is the kitchen light on?"' if a.model_url else ""))
    return 0


def owner(reg, site: SITE.Site):
    """The registry with the site's owner in it: may give commands from this login, known by the given name."""
    from .config import Principal
    if not site.login:
        return reg
    who = next(a for a in reg.actors if a.role == "owner")
    actors = tuple(dataclasses.replace(a, name=site.name, aliases=(*a.aliases, site.name)) if a.id == who.id and site.name else a for a in reg.actors)
    keep = tuple(p for p in reg.principals if (p.kind, p.id) != ("cli", site.login))
    return dataclasses.replace(reg, actors=actors, principals=(*keep, Principal("cli", site.login, who.id)))
