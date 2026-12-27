# -*- coding: utf-8 -*-
"""Klasso teacher conversation source plugin (doc docs/design/inbox-sources/klasso.md): read only the whole conversations klasso-watch drops each round
`<state dir>/convo_cal/klasso/<conversation id>.json` (`services/convo_cal/watch.py::spool_klasso`). Watermark = each file's mtime; unchanged ones aren't reread.
People: the sender's person id is matched via `config/actors.toml [[account]] kind = "klasso_person"` (Alex / Sam registered separately, ⛔ family ids don't all count as owner);
unregistered ones (teachers) have empty sender_actor, the display name only goes into sender.
MUTABLE: the same message id in the spool may first be a preview and later the full text (the klasso_api preview_only flag isn't spooled); on a changed body the latest wins.
Reply: via the registered capability school.klasso_reply (sent only after the owner confirms); the unified table is read-only here."""
from __future__ import annotations

import json

from .. import core as C

MODES = ("poll",)
CAN_REPLY = True
REPLY_VIA = ("school.klasso_reply",)
MUTABLE = True
PERSON_KIND = "klasso_person"


def poll(src: C.Source, state: dict, ctx: C.Ctx) -> C.Batch:
    rel = str(src.opts.get("spool") or "")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        raise C.SourceError(f"opts.spool must be a relative path under the state dir: {rel!r}")
    d = ctx.state_dir / rel
    if not d.is_dir():
        raise C.SourceError(f"conversation drop directory not at {d} (klasso-watch not running?)")
    seen = dict(state.get("files") or {})
    msgs, files, bad = [], {}, 0
    for p in sorted(d.glob("*.json")):
        if p.name.startswith("."):
            continue
        mt = p.stat().st_mtime_ns
        files[p.name] = mt
        if seen.get(p.name) == mt:
            continue
        try:
            conv = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            files[p.name] = seen.get(p.name)          # unreadable (being replaced): read again next round
            bad += 1
            continue
        cid = str(conv.get("cid") or p.stem)
        for m in conv.get("msgs") or []:
            if isinstance(m, dict) and m.get("id"):
                sid = str(m.get("sender_id") or "")
                msgs.append(C.Msg(ext_id=str(m["id"]), sent_at=C.parse_time(m.get("created"), ctx.now), thread=cid,
                                  sender=str(m.get("sender") or ""), sender_actor=ctx.account(PERSON_KIND, sid) if sid else None,
                                  participants=(str(m.get("sender") or ""),), body=str(m.get("text") or ""),
                                  ref={"spool": f"{rel}/{p.name}", "conv": cid, "msg": str(m["id"])}))
    files = {k: v for k, v in files.items() if v is not None}
    return C.Batch(msgs, {"files": files}, f"{bad} conversation files unreadable this round" if bad else "")
