# -*- coding: utf-8 -*-
"""Deals method / technique library - operator CLI (design: docs/design/deals-methods.md).

  index                        method catalog and entry count per node (status as of read time)
  show <M-id>                  all fields, source conversations (with feedback and quotes) and history of one entry
  search [--node N] [--query Q] [--method M3]   same as the method branch of Elsa's deals.search (including the code-built answer)
  sweep [--dry-run]            review (same step as kbctl.py sweep in cron job deals-kb-sweep): re-judge as of today, store changes with evidence
  add --json <file|->          add one entry by hand: {"method": {...}, "sources": [{url, kind, said_at, verdict, evidence}], "method_id": optional "M3",
                               "supersedes": [optional old ids]}
  extract --raw <id> [--write] run method extraction on one raw message (deals_raw) now (Codex -> Claude); shows only by default, --write stores
                               (writes only on the cron host, same lock as deals-kb-ingest)

Exit codes: 0 ok; 1 DB unreachable / write outcome unknown / invalid input / migration 0028 not applied. Log: ~/.local/state/gideon/deals/kb.log.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services" / "deals_kb"))

import kbctl as KC  # shared log / output / cron-host helpers


def _ref(v: str, M) -> int:
    m = M.REF_RE.match(str(v or ""))
    if not m:
        from gideon.deals import kb as K
        raise K.KBError(f"give a method id, e.g. M3: {v!r}")
    return int(m.group(1))


def main(argv: list[str] | None = None, *, mkb=None, agent=None, now: datetime | None = None, out=sys.stdout) -> int:
    from gideon.deals import gate as G
    from gideon.deals import kb as K
    from gideon.deals import manswer as MA
    from gideon.deals import methods as M
    from gideon.deals import mextract as MX
    from gideon.dev import backlogdb as BD
    ap = argparse.ArgumentParser(prog="methodctl", description="Deals method library operations")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("index", help="catalog and entry count per node")
    sh = sub.add_parser("show", help="show one entry")
    sh.add_argument("ref")
    se = sub.add_parser("search", help="method branch of deals.search")
    se.add_argument("--node", default="")
    se.add_argument("--query", default="")
    se.add_argument("--method", default="")
    sw = sub.add_parser("sweep", help="review: re-judge as of today, store changes with evidence")
    sw.add_argument("--dry-run", action="store_true")
    ad = sub.add_parser("add", help="add one method + source conversations by hand (JSON)")
    ad.add_argument("--json", required=True, help="JSON file path, - = stdin")
    ex = sub.add_parser("extract", help="run method extraction on one raw message now")
    ex.add_argument("--raw", type=int, required=True)
    ex.add_argument("--write", action="store_true", help="store (default: show only)")
    a = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    try:
        mkb = mkb or M.default_mkb()
        if mkb is None:
            print("not connected to the NAS gideon DB (config/backlog.toml not in DB mode?)", file=sys.stderr)
            return 1
        if not mkb.ready():
            print("method library tables missing: run bin/gideon-dev backlog db migrate --execute on server first (migration 0028)", file=sys.stderr)
            return 1
        if a.cmd == "index":
            print(KC._dump(mkb.index(now=now)), file=out)
            return 0
        if a.cmd == "show":
            m = mkb.method(_ref(a.ref, M))
            if m is None:
                raise K.KBError(f"no {a.ref} in the method library")
            print(KC._dump({"method": m, "sources": mkb.sources([m["id"]]), "history": mkb.history(int(m["id"]))}), file=out)
            return 0
        if a.cmd == "search":
            res = mkb.search(node=a.node, query=a.query, method=a.method, now=now)
            res["answer"] = MA.render(res)
            print(KC._dump(res), file=out)
            print("\n" + res["answer"], file=out)
            return 0 if G.problem(res["answer"], G.ctx_of(res, a.query or None)) is None else 1
        if a.cmd == "sweep":
            r = mkb.sweep(now=now, dry=a.dry_run)
            KC._log(f"methods sweep dry={a.dry_run} checked={r['checked']} changed={[(x['ref'], x['from'], x['to']) for x in r['changed']]} "
                    f"skipped={r['skipped']}")
            print(KC._dump(r), file=out)
            return 0
        if a.cmd == "add":
            return _add(a, mkb, M, K, BD, now=now, out=out)
        return _extract(a, mkb, MX, now=now, out=out, agent=agent)
    except (K.KBError, M.MethodCatalogError, M.WriteConflict, json.JSONDecodeError, OSError) as e:
        print(f"invalid input / unreadable: {e}", file=sys.stderr)
        return 1
    except (K.UnknownWrite, BD.UnknownOutcome) as e:
        KC._log(f"methods {a.cmd} UNKNOWN {type(e).__name__} {str(e)[:200]}")
        print(f"outcome unknown, ⛔ do not re-run, check with show first: {str(e)[:200]}", file=sys.stderr)
        return 1
    except BD.DbError as e:
        KC._log(f"methods {a.cmd} DBERROR {type(e).__name__} {str(e)[:200]}")
        print(f"DB error ({type(e).__name__}): {str(e)[:200]}", file=sys.stderr)
        return 1


def _add(a, mkb, M, K, BD, *, now, out) -> int:
    raw = sys.stdin.read() if a.json == "-" else Path(a.json).read_text(encoding="utf-8")
    d = json.loads(raw)
    if not isinstance(d, dict):
        raise K.KBError('JSON top level must be an object: {"method": …, "sources": […]}')
    mid = _ref(d["method_id"], M) if d.get("method_id") else None
    if not isinstance(d.get("supersedes") or [], list):         # ⛔ a string "12" would be iterated char by char as M1, M2
        raise K.KBError("supersedes must be a list of ids, e.g. [\"M3\"]")
    target = _target(mkb, M, d.get("method") or {}, mid)   # the entry this call will actually write (merge by key / follow supersede chain); ⛔ never find out after writing that it supersedes itself
    olds = []
    for old in d.get("supersedes") or []:              # validate everything before writing (⛔ never discover a bad id after writing)
        oid = _ref(old, M)
        if mkb.method(oid) is None:
            raise K.KBError(f"supersedes entry {old!r} is not an id in the DB")
        if oid in (mid, target):                       # ⛔ writing sources into M3 and then finding M3 supersedes itself
            raise K.KBError(f"method_id and supersedes are both M{oid}: an entry cannot supersede itself")
        olds.append(oid)
    r = mkb.put(d.get("method") or {}, d.get("sources") or [], method_id=mid, now=now)
    new = r["method"]
    KC._log(f"methods add {r['outcome']} {M.ref(new)} node={new['node']} status={new['status']} key={new['key'][:80]}")
    done = []
    for oid in olds:
        try:
            mkb.supersede(oid, int(new["id"]), now=now)
        except (K.KBError, K.UnknownWrite, BD.DbError, OSError) as e:
            # The new entry is already written: however superseding fails, report the new id (same as kbctl add)
            unknown = isinstance(e, K.UnknownWrite)
            print(KC._dump({"outcome": r["outcome"], "ref": M.ref(new), "superseded": done, "failed": f"M{oid}", "unknown": unknown}),
                  file=out)
            print(f"new entry stored {M.ref(new)}, but M{oid} {'supersede outcome unknown, ⛔ do not re-run, check with show first' if unknown else 'supersede not marked'}: "
                  f"{str(e)[:200]}", file=sys.stderr)
            return 1
        done.append(f"M{oid}")
    print(KC._dump({"outcome": r["outcome"], "ref": M.ref(new), "status": new["status"], "status_reason": new["status_reason"],
                    "superseded": done}), file=out)
    return 0


def _target(mkb, M, method: dict, mid: int | None) -> int | None:
    """The entry put would write: method_id or the match by key, followed along superseded_by (same as MethodKB.put). Unrecognised / new -> None."""
    cur = mkb.method(mid) if mid is not None else None
    if cur is None and mid is None and isinstance(method, dict) and method.get("node"):
        key = method.get("key") or (M.method_key(str(method["node"]).strip().lower(), M._clean_str(str(method.get("title") or "").strip()))
                                    if method.get("title") else "")
        cur = mkb.by_key(M._clean_str(key)) if key else None
    hops = 0
    while cur is not None and cur["status"] == "superseded" and cur.get("superseded_by") and hops < 10:
        cur, hops = mkb.method(int(cur["superseded_by"])), hops + 1
    return int(cur["id"]) if cur else None


def _extract(a, mkb, MX, *, now, out, agent) -> int:
    """Run method extraction on one raw message now; --write stores (only on the cron host, holding the same lock; ⛔ racing deals-kb-ingest on the same row)."""
    prog = MX.Progress(mkb.pg, mkb.schema)
    agent = agent or MX.make_agent(log=KC._log)
    if not a.write:
        from gideon.deals import kb as K
        row = prog.raw(a.raw)
        if row is None:
            print(f"no raw message #{a.raw}", file=sys.stderr)
            return 1
        from gideon.deals import extract as X
        try:
            mats = MX.cloud_safe(MX.materials_of(row))
        except X.ExtractError as e:
            print(f"cannot build material from this raw message: {e}", file=sys.stderr)
            return 1
        if not mkb.cat.mentions(" ".join(f"{m['label']} {m['text']}" for m in mats)):   # same code pre-filter as the write path (⛔ wasted model calls)
            print("mentions no topic / channel in the method catalog: the write path would record skipped, model not called", file=out)
            return 0
        rec = MX.extract(mats, agent=agent, cat=mkb.cat, known=MX.known_methods(mkb, mats), today=K._today(now))
        print(KC._dump(rec), file=out)
        return 0 if rec["ok"] else 1
    import fcntl
    from gideon.deals import raw as R
    from gideon.hostid import host_id
    here, there = host_id(), KC._ingest_host()
    if here != there:
        print(f"methods are stored only on {there} (same lock as cron job deals-kb-ingest); this host ({here}) may only run without --write", file=sys.stderr)
        return 1
    path = R.inbox_path().parent / "ingest.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("cron job deals-kb-ingest is running; retry in a few minutes", file=sys.stderr)
            return 1
        row = prog.raw(a.raw)                          # read only after taking the lock (⛔ a pre-lock read may be stale: the cron job may have just processed it)
        if row is None:
            print(f"no raw message #{a.raw}", file=sys.stderr)
            return 1
        try:          # process rejects stored / unknown / skipped / abandoned rows (⛔ replaying an unknown-outcome write)
            got = MX.process(row, mkb=mkb, prog=prog, agent=agent, now=now, max_tries=mkb.cat.max_tries, log=KC._log)
        except MX.MethodRawConflict as e:
            print(f"progress for this row just changed, nothing written: {e}", file=sys.stderr)
            return 1
    print(KC._dump(got.get("mstate")), file=out)
    return 0 if (got.get("mstate") or {}).get("status") in ("done", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main())
