# -*- coding: utf-8 -*-
"""Inbox secretary · per-source sync into the unified message table (bl-619e6951, manual docs/design/inbox.md).

One round (`sync`): for every enabled poll source whose runs_on is this host — read the watermark `<state dir>/inbox/<id>.json` → plugin poll → core redaction / direction →
write the table and read back → **advance the watermark only after a successful write** → archive what is past retention. A failing source only records itself (watermark stays, reread from there next round; writes are idempotent), others carry on.
A dry run (real=False) only reads sources, writes no table and saves no watermark. Push sources are fed by a service via `feed` (same redaction / write / readback)."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import core as C
from .store import MsgStore, UnknownWrite


@dataclass
class Report:
    source: str
    status: str                     # ok / dry / skip / error / unknown
    read: int = 0
    new: int = 0
    dup: int = 0
    archived: int = 0
    note: str = ""
    sample: list = field(default_factory=list)

    def line(self) -> str:
        bits = [f"{self.source}: {self.status}", f"read {self.read}"]
        if self.status == "ok":
            bits += [f"new {self.new}", f"existing {self.dup}", f"archived {self.archived}"]
        return " · ".join(bits) + (f" · {self.note}" if self.note else "")


def state_root() -> Path:
    from ..agents.base import state_dir
    return state_dir()


def _state_path(root: Path, sid: str) -> Path:
    return root / "inbox" / f"{sid}.json"


def load_state(root: Path, sid: str) -> dict:
    """Watermark file; raises if broken (⛔ treating it as empty rereads from scratch —— Gmail would backfill the whole range; let someone see it)."""
    p = _state_path(root, sid)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise C.SourceError(f"watermark file is broken {p}: {type(e).__name__}") from e
    if not isinstance(d, dict):
        raise C.SourceError(f"watermark file is not an object {p}")
    return d


def save_state(root: Path, sid: str, state: dict) -> None:
    p = _state_path(root, sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _rows(src: C.Source, ctx: C.Ctx, msgs: list[C.Msg], max_body: int) -> list[dict]:
    owner = ctx.owner(src)
    out, seen = [], set()
    for m in msgs:
        r = C.row(src, owner, m, max_body=max_body, fetched=ctx.now)
        if r["ext_id"] in seen:                 # duplicates within one batch (one mail, two UIDs) are passed once: ⛔ one INSERT must not collide with itself
            continue
        seen.add(r["ext_id"])
        out.append(r)
    return out


def _why(e: Exception) -> str:
    """Error text goes to the cron log (logship uploads it): only errors we wrote ourselves (SourceError / InboxError) keep their message;
    others (store / IMAP / parsing) log only the class name —— a Pg.run exception may carry a stdout tail holding unredacted messages (dev-review round 2)."""
    if isinstance(e, (C.SourceError, C.InboxError)):
        return f"{type(e).__name__}: {str(e)[:300]}"
    return type(e).__name__


def sync_one(src: C.Source, *, store: MsgStore | None, ctx: C.Ctx, real: bool, max_body: int = 20000) -> Report:
    try:
        state = load_state(ctx.state_dir, src.id)
        mod = C.plugin(src.plugin)
        batch = mod.poll(src, state, ctx)
        rows = _rows(src, ctx, batch.msgs, max_body)
    except Exception as e:                      # plugins fail in all sorts of ways (IMAP / file / store): this source fails this round, watermark stays, others carry on
        return Report(src.id, "error", note=_why(e))
    if not real:                                # only a manual dry run shows a few samples in the terminal; ⛔ real runs (cron log is uploaded by logship) never print message content
        sample = [f"{r['sent_at']:%m-%d %H:%M} {r['direction']} {r['sender'][:40]} | {(r['subject'] or r['body'])[:60]!r}"
                  for r in rows[-3:]]
        return Report(src.id, "dry", read=len(rows), note=batch.note, sample=sample)
    if store is None:
        return Report(src.id, "error", read=len(rows), note="no unified message table connection (file mode?)")
    try:
        new, dup = store.put(rows, mutable=bool(getattr(mod, "MUTABLE", False))) if rows else (0, 0)
    except UnknownWrite as e:
        return Report(src.id, "unknown", read=len(rows), note=f"{e}; watermark not moved, reread next round (writes are idempotent)")
    except Exception as e:
        return Report(src.id, "error", read=len(rows), note=f"table write failed {_why(e)}; watermark not moved")
    try:
        save_state(ctx.state_dir, src.id, batch.state)
    except OSError as e:                        # watermark cannot be saved: rereading what was written only dedups, ⛔ do not interrupt other sources
        return Report(src.id, "error", read=len(rows), new=new, dup=dup, note=f"written, saving watermark failed {type(e).__name__}")
    try:
        archived = store.archive(src.id, ctx.now - timedelta(days=src.retain_days))
    except Exception as e:
        return Report(src.id, "error", read=len(rows), new=new, dup=dup, note=f"written, archiving failed {type(e).__name__}")
    return Report(src.id, "ok", read=len(rows), new=new, dup=dup, archived=archived, note=batch.note)


def sync(srcs: list[C.Source], *, store: MsgStore | None, ctx: C.Ctx, host: str, real: bool,
         only: tuple[str, ...] = (), max_body: int = 20000) -> list[Report]:
    out = []
    for s in srcs:
        if only and s.id not in only:
            continue
        if not s.enabled:
            out.append(Report(s.id, "skip", note="enabled = false"))
        elif s.runs_on != host:
            out.append(Report(s.id, "skip", note=f"runs_on = {s.runs_on}, this host {host}"))
        elif s.fetch != "poll":                 # push sources are not fetched, but retention archiving still happens here (⛔ else pushed items never expire)
            out.append(_archive_only(s, store=store, ctx=ctx, real=real))
        else:
            out.append(sync_one(s, store=store, ctx=ctx, real=real, max_body=max_body))
    return out


def _archive_only(src: C.Source, *, store: MsgStore | None, ctx: C.Ctx, real: bool) -> Report:
    if not real or store is None:
        return Report(src.id, "skip", note="push source, fed by a service via feed")
    try:
        n = store.archive(src.id, ctx.now - timedelta(days=src.retain_days))
    except Exception as e:
        return Report(src.id, "error", note=f"push source archiving failed {_why(e)}")
    return Report(src.id, "skip", archived=n, note=f"push source, fed by a service via feed; archived {n}")


def feed(source_id: str, msgs: list[C.Msg], *, store: MsgStore, reg=None, path: Path | None = None,
         now: datetime | None = None, host: str | None = None) -> tuple[int, int]:
    """Entry for push sources: a service pushes new messages in (same redaction / direction / write readback). The source must be registered with fetch = push, and only on its runs_on."""
    srcs, conf = C.load(path, reg)
    src = next((s for s in srcs if s.id == source_id), None)
    if src is None:
        raise C.InboxError(f"no registered source {source_id}")
    if src.fetch != "push" or not src.enabled:
        raise C.InboxError(f"source {source_id} is not an enabled push source")
    if host is None:
        from ..hostid import host_id
        host = host_id()
    if host != src.runs_on:
        raise C.InboxError(f"source {source_id} is only received on {src.runs_on}; this host is {host}")
    from ..config import registry
    ctx = C.Ctx(reg=reg if reg is not None else registry(), now=now or datetime.now(timezone.utc), state_dir=state_root())
    return store.put(_rows(src, ctx, msgs, int((conf.get("store") or {}).get("max_body", 20000))),
                     mutable=bool(getattr(C.plugin(src.plugin), "MUTABLE", False)))


# ---------------------------------------------------------------- CLI

def _lock(root: Path):
    p = root / "inbox" / "sync.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def main(argv: list[str] | None = None) -> int:
    from ..config import registry
    from ..hostid import host_id
    from .store import default_store
    ap = argparse.ArgumentParser(prog="inbox", description="Inbox secretary unified message table (docs/design/inbox.md)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="validate config/inbox.toml")
    sp = sub.add_parser("sync", help="sync (dry run by default)")
    sp.add_argument("--real", action="store_true", help="really write the table and save watermarks")
    sp.add_argument("--source", action="append", default=[], help="sync only this source (repeatable)")
    rp = sub.add_parser("recent", help="read-only view of the latest rows")
    rp.add_argument("--source", default="")
    rp.add_argument("--grep", default="")
    rp.add_argument("--limit", type=int, default=20)
    sub.add_parser("counts", help="row count per source")
    a = ap.parse_args(argv)
    try:
        srcs, conf = C.load()
    except C.InboxError as e:
        print(f"⛔ {e}")
        return 2
    if a.cmd == "check":
        for s in srcs:
            print(f"{s.id}: {s.plugin} · {s.fetch} · {s.access}{'→' + s.reply_via if s.reply_via else ''} · "
                  f"{s.account_kind}:{s.account} · {s.runs_on} · scrub={list(s.scrub)}")
        print(f"✓ {len(srcs)} sources validated")
        return 0
    store = default_store()
    if a.cmd in ("recent", "counts"):
        if store is None:
            print("⛔ no unified message table connection (file mode?)")
            return 2
        if a.cmd == "counts":
            for sid, r in store.counts().items():
                print(f"{sid}: {r['n']} rows (archived {r['archived']}), latest {r['last']}")
            return 0
        for r in store.recent(source=a.source, grep=a.grep, limit=a.limit):
            print(f"{r['sent_at'][:16]} {r['source']} {r['direction']} {r['sender'][:40]} | {r['subject'][:60]} | {r['body'][:80]!r}")
        return 0
    root = state_root()
    lk = _lock(root) if a.real else None
    if a.real and lk is None:
        print("the previous inbox-sync is still running, skipping this round")
        return 0
    ctx = C.Ctx(reg=registry(), now=datetime.now(timezone.utc), state_dir=root,
                deps={"pg": store.pg, "schema": store.schema} if store is not None else {})
    reps = sync(srcs, store=store, ctx=ctx, host=host_id(), real=a.real, only=tuple(a.source),
                max_body=int((conf.get("store") or {}).get("max_body", 20000)))
    print(f"inbox-sync {ctx.now.astimezone():%Y-%m-%d %H:%M} {'real write' if a.real else 'dry run'}")
    for r in reps:
        print("  " + r.line())
        for s in r.sample:
            print("      " + s)
    return 1 if any(r.status in ("error", "unknown") for r in reps) else 0


if __name__ == "__main__":
    sys.exit(main())
