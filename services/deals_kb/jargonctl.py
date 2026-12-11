# -*- coding: utf-8 -*-
"""Operator CLI for the deals jargon glossary (design: docs/design/deals-glossary.md). Read-only except resolve.

  stats                 seed entries, auto-learned on this host, pending queue size, already looked up
  ask "DP 是什么意思" ("what does DP mean")  same as the jargon branch of Elsa's deals.search (code-built answer; unknown terms go to the pending queue)
  hits --text …         which entries this text would inject (reads stdin without --text)
  pending               pending lookup queue
  review                auto-learned entries awaiting review + TOML ready to paste into config/deals_glossary.toml (seed duplicates flagged)
  resolve [--seconds N] look up a batch of pending terms now (online via the consult chain, written to local learned.json; the cron job does this at the end of each ingest.py run)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def main(argv: list[str] | None = None, *, out=sys.stdout, resolver=None) -> int:
    from gideon.deals import jargon as J          # import only after src is on sys.path (same as kbctl)
    ap = argparse.ArgumentParser(prog="jargonctl", description="Deals jargon glossary")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats", help="entry / pending counts")
    a = sub.add_parser("ask", help="ask a jargon question like Elsa")
    a.add_argument("question")
    h = sub.add_parser("hits", help="which entries a text would inject")
    h.add_argument("--text", default=None)
    sub.add_parser("pending", help="pending lookup queue")
    sub.add_parser("review", help="auto-learned entries awaiting review")
    r = sub.add_parser("resolve", help="look up a batch of pending terms now")
    r.add_argument("--seconds", type=int, default=J.RESOLVE_MAX_S)
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "stats":
            es = J.default().entries()
            asked = J._read(J.asked_path(), "terms", dict)
            print(json.dumps({"seed": sum(1 for e in es if e.status != "auto"), "auto": sum(1 for e in es if e.status == "auto"),
                              "pending": len(J.pending()), "asked": len(asked)}, ensure_ascii=False), file=out)
        elif ns.cmd == "ask":
            res = J.answer(ns.question)
            print(res["answer"] if res else "(not a jargon question; Elsa would search the KB as a normal deals question)", file=out)
        elif ns.cmd == "hits":
            text = ns.text if ns.text is not None else sys.stdin.read()
            print(J.block(text) or "(no matches)", file=out)
        elif ns.cmd == "pending":
            print(json.dumps(J.pending(), ensure_ascii=False, indent=1), file=out)
        elif ns.cmd == "review":
            rows = J.review()
            for x in rows:
                mark = "  <- seed already has this term / alias; can be removed from learned.json after review" if x["in_seed"] else ""
                print(f"# {x['term']} (learned_by {x['learned_by']}, {x['first_seen']}, read for task {x['learned_for']}){mark}", file=out)
                print(x["toml"] + "\n", file=out)
            if not rows:
                print("(no auto-learned entries on this host)", file=out)
        elif ns.cmd == "resolve":
            res = (resolver or J.make_resolver(log=lambda s: print(s, file=out)))(ns.seconds)
            print(json.dumps(res, ensure_ascii=False), file=out)
    except (OSError, ValueError) as e:
        print(f"glossary unreadable: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
