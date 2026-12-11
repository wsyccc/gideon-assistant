# -*- coding: utf-8 -*-
"""Deals knowledge base - operator CLI (design: docs/design/deals-kb.md).

  sweep [--dry-run]            cron job deals-kb-sweep (server, daily after local midnight): past deadline -> expired;
                               no deadline and no new source for stale_days -> stale; rewrites node summaries. --dry-run lists only.
                               Same pass re-reviews the method library (methods.MethodKB.sweep): long unmentioned -> needs review, reported broken -> invalid, with evidence.
  add --json <file|->          add one entry by hand / from the extraction pipeline: {"offer": {...}, "source": {...}, "offer_id": optional, "supersedes": [optional old ids]}
  show <O-id>                  all fields, sources and history of one entry
  index                        catalog and entry count per node
  search [--node N] [--query Q] [--offer O12]   same as Elsa's deals.search (including the code-built answer)
  summarize [--node N] [--max N] [--force] [--dry-run]
                               model rewrites node summaries (same as the last step of each deals-kb-ingest run): changed nodes -> Codex -> Claude
                               -> stored in deals_node.page only after code checks; --node limits to one node / category, --force rewrites even if fresh, --dry-run shows without writing

Exit codes: 0 ok; 1 DB unreachable / write outcome unknown / invalid input. Log: ~/.local/state/gideon/deals/kb.log.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def log_path() -> Path:
    from gideon.agents.base import state_dir
    return state_dir() / "deals" / "kb.log"


def _log(line: str) -> None:
    """Write the operator log; on failure only warn (a log failure must not report an already-written entry as failed)."""
    try:
        log_path().parent.mkdir(parents=True, exist_ok=True)
        with log_path().open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {line}\n")
    except OSError as e:
        print(f"⚠ log not written ({type(e).__name__}): {line[:200]}", file=sys.stderr)


def _dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1, default=str)


def main(argv: list[str] | None = None, *, kb=None, now: datetime | None = None, out=sys.stdout, page_agent=None) -> int:
    from gideon.deals import nodepage as NP
    from gideon.deals import gate as G          # import only after src is on sys.path (same as deals_watch)
    from gideon.deals import kb as K
    from gideon.dev import backlogdb as BD
    ap = argparse.ArgumentParser(prog="kbctl", description="Deals knowledge base operations")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sw = sub.add_parser("sweep", help="mark expired / stale, rewrite node summaries")
    sw.add_argument("--dry-run", action="store_true")
    ad = sub.add_parser("add", help="add one offer + source (JSON)")
    ad.add_argument("--json", required=True, help="JSON file path, - = stdin")
    sh = sub.add_parser("show", help="show one entry")
    sh.add_argument("ref")
    sub.add_parser("index", help="catalog and entry count per node")
    se = sub.add_parser("search", help="same as deals.search")
    se.add_argument("--node", default="")
    se.add_argument("--query", default="")
    se.add_argument("--offer", default="")
    dg = sub.add_parser("summarize", help="model rewrites node summaries")
    dg.add_argument("--node", default="")
    dg.add_argument("--max", type=int, default=0, help="max nodes (default [node_page] max_per_run, at least 1)")
    dg.add_argument("--force", action="store_true", help="rewrite even if the stored page is fresh (requires --node)")
    dg.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        kb = kb or K.default_kb()
        if kb is None:
            print("not connected to the NAS gideon DB (config/backlog.toml not in DB mode?)", file=sys.stderr)
            return 1
        if a.cmd == "sweep":
            r = kb.sweep(now=now, dry=a.dry_run)
            _log(f"sweep dry={a.dry_run} checked={r['checked']} expired={[x['ref'] for x in r['expired']]} "
                 f"stale={[x['ref'] for x in r['stale']]} skipped={r['skipped']} nodes={len(r['nodes'])} unknown_nodes={r['unknown_nodes']}")
            r["methods"] = _method_sweep(kb, now=now, dry=a.dry_run)
            print(_dump(r), file=out)
            if r["unknown_nodes"]:
                print(f"⚠ DB has nodes missing from the catalog (config/deals_kb.toml changed?): {', '.join(r['unknown_nodes'])}", file=sys.stderr)
            mu = (r["methods"] or {}).get("unknown_nodes") or []
            if mu:
                print(f"⚠ method library has nodes missing from the catalog (config/deals_methods.toml changed?): {', '.join(mu)}", file=sys.stderr)
            return 1 if (r["methods"] or {}).get("error") else 0
        if a.cmd == "add":
            raw = sys.stdin.read() if a.json == "-" else Path(a.json).read_text(encoding="utf-8")
            d = json.loads(raw)
            if not isinstance(d, dict):
                raise K.KBError("JSON top level must be an object: {\"offer\": …, \"source\": …}")
            oid = d.get("offer_id")
            if oid is not None:
                m = K.REF_RE.match(str(oid))
                if not m:
                    raise K.KBError(f"offer_id must be an id: {oid!r}")
                oid = int(m.group(1))
            olds = []
            for old in d.get("supersedes") or []:          # validate everything before writing (never discover a bad id after writing the new entry)
                m = K.REF_RE.match(str(old))
                if not m or kb.offer(int(m.group(1))) is None:
                    raise K.KBError(f"supersedes entry {old!r} is not an id in the DB")
                olds.append(int(m.group(1)))
            r = kb.put(d.get("offer") or {}, d.get("source") or {}, offer_id=oid, now=now)
            new = r["offer"]
            _log(f"add {r['outcome']} {K.ref(new)} node={new['node']} status={new['status']} key={new['key'][:80]}")
            done = []
            for old_id in olds:
                try:
                    kb.supersede(old_id, int(new["id"]), now=now)
                except (K.KBError, K.UnknownWrite, BD.DbError) as e:
                    # The new entry is already written: however superseding fails, report the new id (otherwise the caller
                    # does not know it exists and re-runs add). Written but unconfirmed (UnknownWrite: no reply / unclear readback)
                    # -> outcome unknown; a read timeout before superseding (BD.UnknownOutcome) wrote nothing -> not marked.
                    unknown = isinstance(e, K.UnknownWrite)
                    _log(f"supersede {'UNKNOWN' if unknown else 'FAILED'} O{old_id} -> {K.ref(new)}: {type(e).__name__} {str(e)[:200]}")
                    print(_dump({"outcome": r["outcome"], "ref": K.ref(new), "superseded": done, "failed": f"O{old_id}",
                                 "unknown": unknown}), file=out)
                    how = "supersede outcome unknown, ⛔ do not re-run, check with show first" if unknown else "supersede not marked"
                    print(f"new entry stored {K.ref(new)}, but O{old_id} {how}: {str(e)[:200]}", file=sys.stderr)
                    return 1
                done.append(f"O{old_id}")
            print(_dump({"outcome": r["outcome"], "ref": K.ref(new), "status": new["status"],
                         "status_reason": new["status_reason"], "superseded": done}), file=out)
            return 0
        if a.cmd == "show":
            m = K.REF_RE.match(a.ref)
            if not m:
                raise K.KBError(f"give an id, e.g. O12: {a.ref!r}")
            o = kb.offer(int(m.group(1)))
            if o is None:
                raise K.KBError(f"no {a.ref} in the DB")
            print(_dump({"offer": o, "sources": kb.sources([o["id"]]), "history": kb.history(int(o["id"]))}), file=out)
            return 0
        if a.cmd == "index":
            print(_dump(kb.index(now=now)), file=out)
            return 0
        if a.cmd == "summarize":
            return _summarize(a, kb, NP, now=now, out=out, agent=page_agent)
        res = kb.search(node=a.node, query=a.query, offer=a.offer, now=now)
        res["answer"] = G.render(res)
        from gideon.gateway.slim import TOOL_LIMIT
        K.fit_pages(res, TOOL_LIMIT)                    # same payload deals.search gives Elsa
        print(_dump(res), file=out)
        print("\n" + res["answer"], file=out)
        return 0
    except (K.KBError, NP.PageConfigError, json.JSONDecodeError, OSError) as e:
        print(f"invalid input / unreadable: {e}", file=sys.stderr)
        return 1
    except K.UnknownWrite as e:
        _log(f"{a.cmd} UNKNOWN {e}")
        print(f"outcome unknown, ⛔ do not re-run, check with show first: {e}", file=sys.stderr)
        return 1
    except BD.UnknownOutcome as e:                     # timed out mid-write / reply lost: may already be written
        _log(f"{a.cmd} UNKNOWN {type(e).__name__} {str(e)[:200]}")
        print(f"outcome unknown (no reply from DB), ⛔ do not re-run, check with show / index first: {str(e)[:200]}", file=sys.stderr)
        return 1
    except BD.DbError as e:
        _log(f"{a.cmd} DBERROR {type(e).__name__} {str(e)[:200]}")
        print(f"DB error ({type(e).__name__}): {str(e)[:200]}", file=sys.stderr)
        return 1


def _method_sweep(kb, *, now, dry: bool) -> dict:
    """Daily method-library review: migration 0028 not applied -> skip (ready=False); catalog unreadable / review outcome unknown
    -> error (rc 1; the offer half still counts as done). DB unreachable / errors propagate to the caller (same as the offer half)."""
    from gideon.deals import kb as K
    from gideon.deals import methods as M
    try:
        mkb = M.MethodKB(kb.pg, kb.schema)
    except M.MethodCatalogError as e:
        _log(f"sweep methods ERROR method catalog unreadable: {e}")
        return {"ready": False, "error": f"method catalog unreadable: {e}"}
    from gideon.dev import backlogdb as BD
    try:          # offer half is already written: a method-half error is reported for this half only (do not drop the offer receipt)
        if not mkb.ready():
            return {"ready": False}
        r = mkb.sweep(now=now, dry=dry)
    except K.UnknownWrite as e:
        _log(f"sweep methods UNKNOWN {e}")
        return {"ready": True, "error": f"outcome unknown, ⛔ do not re-run, check with methodctl show first: {str(e)[:200]}"}
    except BD.DbError as e:
        _log(f"sweep methods DBERROR {type(e).__name__} {str(e)[:200]}")
        return {"ready": None, "error": f"method review not done ({type(e).__name__}), retried on next sweep"}
    _log(f"sweep methods dry={dry} checked={r['checked']} changed={[(x['ref'], x['from'], x['to']) for x in r['changed']]} "
         f"skipped={r['skipped']} unknown_nodes={r['unknown_nodes']}")
    return {"ready": True, **r}


def _summarize(a, kb, NP, *, now, out, agent) -> int:
    """kbctl summarize: same as the cron step (NP.run); can target one node / category, force a rewrite, or dry-run."""
    cfg = NP.load_config()
    if not 0 <= a.max <= 10:
        print("--max must be between 1 and 10", file=sys.stderr)
        return 1
    only = None
    if a.node:
        nodes = kb.cat.resolve(a.node)
        if not nodes:
            print(f"node {a.node!r} is not in the catalog", file=sys.stderr)
            return 1
        only = [n.id for n in nodes]
    elif a.force:
        print("--force requires --node (⛔ rewriting every node at once)", file=sys.stderr)
        return 1
    lk = None
    if not a.dry_run:
        # Same lock as the deals-kb-ingest cron job (otherwise a paused writer overwrites the fresh page after its hash check);
        # the lock is host-local, so only write on the cron host (other machines can reach the same DB too).
        import fcntl
        from gideon.deals import raw as R
        from gideon.hostid import host_id
        here, there = host_id(), _ingest_host()
        if here != there:
            print(f"node summaries are written only on {there} (same lock as cron job deals-kb-ingest); this host ({here}) may only --dry-run", file=sys.stderr)
            return 1
        path = R.inbox_path().parent / "ingest.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        lk = open(path, "w")
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lk.close()
            print("cron job deals-kb-ingest is running (it also rewrites node summaries at the end); retry in a few minutes", file=sys.stderr)
            return 1
    try:
        r = NP.run(kb, agent or NP.make_agent(log=_log), now=now or datetime.now(timezone.utc), max_n=a.max or max(1, cfg["max_per_run"]),
                   max_tries=cfg["max_tries"], only=only, force=a.force, dry=a.dry_run, log=_log)
    finally:
        if lk is not None:
            lk.close()
    _log(f"summarize dry={a.dry_run} ready={r['ready']} pending={r['pending']} written={[x['node'] for x in r['written']]} "
         f"reused={[x['node'] for x in r['reused']]} failed={[x['node'] for x in r['failed']]} errors={r['errors']}")
    pages = r.pop("pages")
    print(_dump(r), file=out)
    for node, page in pages.items():
        print(f"\n==== {node}\n{page}", file=out)
    # Not written (no model output passed) / entries changed during generation and not stored: both count as not done
    return 0 if r["ready"] and not r["errors"] and not r["failed"] and not r["skipped"] else 1


def _ingest_host() -> str:
    """Which host the deals-kb-ingest cron job is registered on (config/services.toml is the source of truth)."""
    import tomllib
    for s in tomllib.loads((ROOT / "config" / "services.toml").read_text(encoding="utf-8")).get("service", []):
        if s.get("id") == "deals-kb-ingest":
            return str(s.get("host") or "")
    return ""


if __name__ == "__main__":
    sys.exit(main())
