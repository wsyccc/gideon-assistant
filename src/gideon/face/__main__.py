# -*- coding: utf-8 -*-
"""bin/gideon-python -m gideon.face <subcommand> (runs on the server; design: docs/design/face-id.md).

  enroll [--limit N]     extract faces from the config/face.toml photo source (resumable) and cluster them; print cluster sizes and worker peak memory
  propose [--real]       DM each cluster montage to the owner for naming (dev sessions default to dry-run)
  name 1=mia 3=sam   name clusters directly into the gallery without a thread (then deletes all intermediate data)
  purge                  delete enrollment intermediate data (all face embeddings / crops / montages)
  status                 progress and per-person sample counts in the gallery (no embeddings printed)
  recognize img…         match local images (prints only position / naming level / similarity, never embeddings)
"""
from __future__ import annotations

import argparse
import sys

from . import engine, enroll, gallery


def add_commands(ap: argparse.ArgumentParser) -> None:
    """Subcommands are registered in this one place; the `bin/gideon face` parser uses it too (doc-flag parity: tests/test_doc_flag_parity.py)."""
    sub = ap.add_subparsers(dest="face_cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--limit", type=int, default=0)
    p = sub.add_parser("propose")
    p.add_argument("--real", action="store_true")
    n = sub.add_parser("name")
    n.add_argument("pairs", nargs="+")
    sub.add_parser("purge")
    sub.add_parser("status")
    r = sub.add_parser("recognize")
    r.add_argument("images", nargs="+")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gideon.face")
    add_commands(ap)
    return run(ap.parse_args(argv))


def run(a: argparse.Namespace) -> int:
    try:
        if a.face_cmd == "enroll":
            cfg = enroll.load_cfg()
            print(enroll.dump(enroll.scan(host=cfg["host"], src=cfg["dir"], limit=a.limit)))
            cl = enroll.make_clusters()
            print(enroll.dump([{"cluster": c["n"], "faces": c["size"]} for c in cl]))
            print(f"worker peak memory {engine.peak_child_rss_mb():.0f} MB")
        elif a.face_cmd == "propose":
            print(enroll.propose(real=a.real))
        elif a.face_cmd == "name":
            from .. import config as C
            try:
                mapping = enroll.resolve_pairs(a.pairs, C.load(check_handlers=False))
            except ValueError as ex:
                print(str(ex), file=sys.stderr)
                return 2
            try:
                print(enroll.dump(enroll.apply_names(mapping)))
            except enroll.StaleBatch:
                print("no clusters waiting to be named (run enroll first)", file=sys.stderr)
                return 2
        elif a.face_cmd == "purge":
            enroll.purge()
            print("deleted enrollment intermediate data")
        elif a.face_cmd == "status":
            print(enroll.dump(enroll.status()))
        else:
            faces = gallery.recognize(a.images) or []
            print(enroll.dump([{k: f[k] for k in ("img", "pos", "level", "name", "sim")} for f in faces]))
            print(f"worker peak memory {engine.peak_child_rss_mb():.0f} MB")
    except engine.FaceUnavailable as ex:
        print(f"face engine unavailable: {ex}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
