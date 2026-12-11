# -*- coding: utf-8 -*-
"""Trade backfill: read-only IMAP scan of broker mail in Gmail, dedup by message_id, extract trades into
gideon.invest_trade.
Usage: bin/gideon-python services/gmail_watch/invest_backfill.py [--box "[Gmail]/All Mail"] [--dry-run]; safe to
rerun (already recorded mail does not call the model again).
Prints a reconciliation at the end: mails scanned / trade confirmations / rows in DB / extraction failures (rerun to
fill failures)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


def backfill(c, conf: dict, store, *, classify=None, box: str = "INBOX", dry_run: bool = False) -> dict:
    from gideon.invest import extract as IX
    from services.gmail_watch import imapfetch as IM
    classify = classify or IX.classify_real
    IM.select_inbox(c, box)
    stats = {"scanned": 0, "candidates": 0, "recorded_mails": 0, "already": 0, "not_trade": 0, "failed": 0, "rows_written": 0}
    seen: set[str] = set()
    for dom in (conf.get("invest") or {}).get("domains", []):
        for uid in IM.uids_from(c, dom):
            h = IM.fetch_headers(c, uid)
            h["message_id"] = h["message_id"] or f"uid-{box}-{uid}"
            if h["message_id"] in seen:
                continue
            seen.add(h["message_id"])
            stats["scanned"] += 1
            body = IM.fetch_body(c, uid)
            if not IX.is_candidate(h, body, conf):
                continue
            stats["candidates"] += 1
            if dry_run:
                continue
            st, n = IX.ingest(h, body, conf, store, classify=classify)
            if st == "recorded":
                stats["recorded_mails"] += 1
                stats["rows_written"] += n
            elif st == "have":
                stats["already"] += 1
            elif st == "not_trade":
                stats["not_trade"] += 1
            else:
                stats["failed"] += 1
    return stats


def main(argv=None) -> int:
    import argparse
    from gideon.invest.store import default_store
    from services.gmail_watch import imapfetch as IM
    from services.gmail_watch.watch import load_conf
    ap = argparse.ArgumentParser()
    ap.add_argument("--box", default="INBOX")
    ap.add_argument("--dry-run", action="store_true", help="only count candidate mails; no model call, no DB write")
    a = ap.parse_args(argv)
    store = default_store()
    if store is None:
        print("NAS gideon database not connected")
        return 1
    c = IM.connect()
    try:
        stats = backfill(c, load_conf(), store, box=a.box, dry_run=a.dry_run)
    finally:
        try:
            c.logout()
        except Exception:
            pass
    print(stats, "total rows in DB:", len(store.rows()))
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
