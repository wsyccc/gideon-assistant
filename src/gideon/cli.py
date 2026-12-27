# -*- coding: utf-8 -*-
"""`gideon` -- the capability call entry point (used by the butler and humans; the Qwen gateway also goes only through here).

    gideon caps [--expert gideon-ha] [--all]     # capability list (enabled only by default)
    gideon experts
    gideon run <capability> [k=v ...] [--request-id ID] [--as cli:alex] [--dev]
    gideon receipts [--limit 20]
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys

from . import config as C
from .core.executor import Executor
from .core.store import Store


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gideon")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("caps", help="capability list")
    p.add_argument("--expert")
    p.add_argument("--all", action="store_true", help="include proposed / disabled")
    p.add_argument("--json", action="store_true")
    sub.add_parser("experts", help="expert list")
    p = sub.add_parser("secret", help="Gideon secret table (master copy in gideon.secret on the Synology, local 600 cache)")
    ssub = p.add_subparsers(dest="verb", required=True)
    x = ssub.add_parser("put", help="read the value from a 600 file, write it to the DB and read back (⛔ values never via argv)")
    x.add_argument("name")
    x.add_argument("--from-file", required=True)
    x = ssub.add_parser("get-to-file", help="DB -> 600 file, sha256 read-back comparison")
    x.add_argument("name")
    x.add_argument("--out", required=True)
    ssub.add_parser("refresh", help="rebuild local caches of known secrets (e.g. ~/.config/gideon/qwen.key)")
    x = ssub.add_parser("digest", help="sha256 of a secret in the DB (value never printed)")
    x.add_argument("name")
    p = sub.add_parser("run", help="call a capability")
    p.add_argument("capability")
    p.add_argument("params", nargs="*", help="k=v")
    p.add_argument("--request-id")
    p.add_argument("--as", dest="principal", help="authenticated principal kind:id (default cli:<local user>)")
    p.add_argument("--dev", action="store_true", help="allow calling disabled (implemented, not yet accepted) capabilities; development only")
    p.add_argument("--anywhere", action="store_true", help="ignore runs_on (development / debugging only)")
    p = sub.add_parser("ask", help="ask the butler in one sentence (needs the Qwen gateway, config ~/.config/gideon/gateway.toml)")
    p.add_argument("text")
    p.add_argument("--as", dest="principal")
    p.add_argument("--message-id", help="source message id (reuse it when the phone resends the same sentence, to prevent duplicate execution)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("say", help="route one sentence to the matching expert session: candidates come from the capability catalog, "
                                   "the model picks only among them, otherwise replies directly with a suggestion")
    p.add_argument("text")
    p.add_argument("--as", dest="principal")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("agent", help="unified agent call (Qwen -> Codex -> Claude, Gideon's own account layer)")
    asub = p.add_subparsers(dest="verb", required=True)
    x = asub.add_parser("status", help="whether each tier / account is usable now (no model calls, no tokens shown)")
    x = asub.add_parser("run", help="run one agent task and print the JSON result")
    x.add_argument("--name", required=True)
    x.add_argument("--prompt-file", required=True)
    x.add_argument("--expect", choices=["json", "marker", "text"], default="json")
    x.add_argument("--keys", default="", help="keys required when expect=json, comma separated")
    x.add_argument("--marker", default="")
    x.add_argument("--tools", choices=["none", "read", "write", "device", "search"], default="none", help="tool permissions (default none)")
    x.add_argument("--timeout", type=int, default=600)
    x.add_argument("--cwd", default="", help="working dir (the read tier can only read files inside it; default an empty temp dir)")
    from .face.__main__ import add_commands as face_commands     # family face recognition: subcommands registered in gideon.face.__main__
    face_commands(sub.add_parser("face", help="family face recognition: enroll / propose / name / purge / status / recognize (see docs/design/face-id.md)"))
    p = sub.add_parser("demo", help="try it on a pretend home: no devices, no accounts, nothing left behind")
    p.add_argument("--serve", action="store_true", help="keep the pretend home running and print commands to try")
    p.add_argument("--port", type=int, default=0)
    p = sub.add_parser("setup", help="your own installation: writes ~/.config/gideon/site.toml (and gateway.toml for a model server)")
    p.add_argument("--name", default="", help="how you are called")
    p.add_argument("--ha-url", default="", help="Home Assistant address, e.g. http://homeassistant.local:8123")
    p.add_argument("--ha-token-file", default="", help="file (mode 600) holding a long-lived access token")
    p.add_argument("--climate", default="", help="thermostat for ha.climate_set, e.g. climate.living_room")
    p.add_argument("--cover", default="", help="curtain for ha.cover_set")
    p.add_argument("--model-url", default="", help="OpenAI-compatible server for `gideon ask`, e.g. http://127.0.0.1:11434/v1")
    p.add_argument("--model", default="", help="model name on that server")
    p.add_argument("--replace", action="store_true", help="overwrite existing files")
    p = sub.add_parser("receipts", help="recent execution receipts")
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("readback", help="deferred read-back of write capabilities (docs/design/executor-writeflow.md)")
    rsub = p.add_subparsers(dest="verb", required=True)
    x = rsub.add_parser("tick", help="resume read-backs that are due, one by one (every minute on server, config/services.toml); prints JSON")
    x.add_argument("--limit", type=int, default=50)
    x = rsub.add_parser("recheck", help="re-judge an unknown receipt later: read back once only (⛔ re-run), took effect → succeeded")
    x.add_argument("request_id")
    x = rsub.add_parser("show", help="show one receipt (with read-back stage / count / next time)")
    x.add_argument("request_id")
    cp = sub.add_parser("catalog", help="expert capability catalog: who can do it, whether / how it is wired -- read-only queries; "
                                        "collection / refresh via bin/gideon-dev catalog")
    csub = cp.add_subparsers(dest="verb", required=True)
    x = csub.add_parser("search", help="search by words (Chinese words expanded via aliases first; readable in one go within 2KB)")
    x.add_argument("words", nargs="+")
    x.add_argument("--expert", help="only this expert (e.g. gideon-ha)")
    x = csub.add_parser("show", help="show one entry in detail")
    x.add_argument("id")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)

    if a.cmd == "face":
        from .face.__main__ import run as face_run
        return face_run(a)
    if a.cmd in ("demo", "setup"):
        from . import demo
        return demo.demo(a.serve, a.port) if a.cmd == "demo" else demo.setup(a)
    try:
        reg = C.registry()
    except C.ConfigError as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 2
    if a.cmd == "experts":
        for e in reg.experts:
            n = sum(1 for c in reg.capabilities if c.expert == e.id and c.enabled)
            print(f"{e.id:16} {e.title}  (enabled capabilities: {n})\n    {e.summary}")
        return 0
    if a.cmd == "secret":
        from pathlib import Path
        from . import secretstore as SS
        try:
            st = SS.load_store()
            if a.verb == "put":
                print(f"{a.name} sha256={st.put(a.name, SS.read_value(Path(a.from_file).expanduser()))[:12]}… (read back)")
            elif a.verb == "get-to-file":
                print(f"{a.name} → {a.out} sha256={st.get_to_file(a.name, Path(a.out).expanduser())[:12]}… (600, read back)")
            elif a.verb == "digest":
                print(st.digest(a.name) or "(not in the DB)")
            else:
                r = st.refresh()
                _print(r)
                return 0 if all(not v.startswith("failed") for v in r.values()) else 1
        except SS.SecretError as e:
            print(f"⛔ {e}", file=sys.stderr)
            return 1
        return 0
    if a.cmd == "caps":
        caps = [c for c in reg.capabilities if (a.all or c.enabled) and (not a.expert or c.expert == a.expert)]
        if a.json:
            _print([{"id": c.id, "expert": c.expert, "title": c.title, "kind": c.kind, "status": c.status,
                     "params": [p.__dict__ for p in c.params]} for c in caps])
            return 0
        for c in caps:
            ps = " ".join(f"{p.name}{'' if p.required else '?'}" for p in c.params)
            where = "/".join(c.runs_on) or "-"
            print(f"[{c.status:8}] {c.id:26} {c.kind:5} @{where:12} {c.title}" + (f"  params: {ps}" if ps else ""))
        return 0
    if a.cmd == "ask":
        import hashlib
        from .gateway import agent
        from .gateway.llm import LLMConfig, LLMUnavailable, LocalLLM
        kind, _, pid = (a.principal or f"cli:{getpass.getuser()}").partition(":")
        mid = a.message_id or "cli-" + hashlib.sha256(a.text.encode()).hexdigest()[:12]
        try:
            llm = LocalLLM(LLMConfig.load(), priority="interactive", purpose="gideon.ask")
            ex = Executor(reg, Store())
            ex.recover()
            r = agent.handle(a.text, principal_kind=kind, principal_id=pid, message_id=mid, llm=llm, executor=ex)
        except LLMUnavailable as e:      # Qwen busy / unavailable -> degrade to cloud Codex -> agy -> Claude text answers (no tools); only then suggest running directly
            from .agents import runner as AR
            from .agents.high import scrub_for_cloud
            res = AR.run_agent(AR.AgentTask(name="gideon-ask-fallback", prompt=scrub_for_cloud(a.text), expect="text",
                                            tools="none", timeout_sec=240), chain=AR.CLOUD_CHAIN)
            if res.ok:
                print(res.text)
                return 0
            print(f"{e}. You can call capabilities directly with bin/gideon run <capability> (bin/gideon caps lists them).")
            return 3
        if a.json:
            _print(r.__dict__)
        else:
            print(r.text)
        return 0
    if a.cmd == "say":
        from .gateway import say as SAY
        kind, _, pid = (a.principal or f"cli:{getpass.getuser()}").partition(":")
        r = SAY.say(a.text, principal_kind=kind, principal_id=pid, reg=reg)
        if a.json:
            _print({**r.__dict__, "ask_path": str(r.ask_path) if r.ask_path else None})
        else:
            print(r.text)
            if r.expert:
                print(f"(dispatched to {r.expert})", file=sys.stderr)
            if r.degraded:
                print(f"(degraded: {r.degraded})", file=sys.stderr)
        return 0 if r.ok else 1
    if a.cmd == "agent":
        from pathlib import Path
        from .agents import runner as AR
        if a.verb == "status":
            _print(AR.status())
            return 0
        task = AR.AgentTask(name=a.name, prompt=Path(a.prompt_file).read_text(encoding="utf-8"), expect=a.expect,
                            required_keys=tuple(k for k in a.keys.split(",") if k), marker=a.marker,
                            tools=a.tools, timeout_sec=a.timeout, cwd=Path(a.cwd).resolve() if a.cwd else None)
        r = AR.run_agent(task)
        _print({"ok": r.ok, "backend": r.backend, "data": r.data, "text": r.text if not r.data else "",
                "attempts": [x.__dict__ for x in r.attempts]})
        return 0 if r.ok else 1
    if a.cmd == "readback":
        from .core import writeflow as WF
        ex = Executor(reg, Store())
        if a.verb == "show":
            rec = ex.store.get(a.request_id)
            _print(rec.as_dict() if rec else {"error": f"no receipt {a.request_id}"})
            return 0 if rec else 1
        if a.verb == "recheck":
            st, msg = WF.recheck(ex, a.request_id)
            _print({"request_id": a.request_id, "status": st, "message": msg})
            return 0 if st == "succeeded" else 1
        out = WF.tick(ex, limit=a.limit)
        _print(out)
        return 1 if out.get("errors") else 0
    if a.cmd == "receipts":
        _print([r.as_dict() for r in Store().recent(a.limit)])
        return 0
    if a.cmd == "catalog":
        # Catalog storage / search logic lives in gideon.dev.catalog (sharing the gideon DB and connection with the backlog,
        # [transport] in config/backlog.toml); this only wires the read-only queries daily Qwen uses to that logic;
        # collection / refresh (writes) are dev operations in `bin/gideon-dev catalog refresh`.
        from .dev import catalog as CT
        from .dev import catalog_aliases as AL
        db, _ = CT.load_db()
        if db is None:
            print("⛔ no config/backlog.toml (store=db); the catalog shares its connection config with the backlog DB")
            return 2
        if a.verb == "search":
            terms = AL.expand(" ".join(a.words))
            print(CT.render_search(db.search(terms, expert=a.expert)))
            return 0
        print(CT.render_show(db.get(a.id), a.id))
        return 0
    if a.cmd == "run":
        params = {}
        for kv in a.params:
            k, sep, v = kv.partition("=")
            if not sep:
                ap.error(f"params must be written as k=v: {kv}")
            params[k] = v
        kind, _, pid = (a.principal or f"cli:{getpass.getuser()}").partition(":")
        ex = Executor(reg, Store(), allow_disabled=a.dev, allow_any_host=a.anywhere)
        ex.recover()
        out = ex.execute(a.capability, params, principal_kind=kind, principal_id=pid, request_id=a.request_id)
        _print(out.as_dict())
        return 0 if out.status == "succeeded" else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
