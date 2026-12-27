# -*- coding: utf-8 -*-
"""Hotmail source plugin (see docs/design/inbox-sources/hotmail.md): reuses the deals mail store `<state dir>/deals/<source>.mails.json`
(written by deals-watch over read-only OAuth IMAP, `services/deals_watch/hotmail.py` store_put, at most 500 mails, newest first). Reads the file only, ⛔ never changes it.
Watermark = set of processed stored-mail ids (only those still in the store, ≤ 500; ⛔ no comparison by stored_at wall clock: a clock step back would skip new mail forever).
Stored mail has no To / References; threads are matched by subject (Re: / Fwd: stripped)."""
from __future__ import annotations

import json

from .. import core as C

MODES = ("poll",)
CAN_REPLY = False
REPLY_VIA: tuple[str, ...] = ()


def poll(src: C.Source, state: dict, ctx: C.Ctx) -> C.Batch:
    rel = str(src.opts.get("store") or "")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        raise C.SourceError(f"opts.store must be a relative path under the state dir: {rel!r}")
    p = ctx.state_dir / rel
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise C.SourceError(f"stored mail file is not at {p} (deals-watch not running?)") from None
    except (OSError, ValueError) as e:
        raise C.SourceError(f"cannot read stored mail file {p}: {type(e).__name__}") from None
    user = str(d.get("user") or "").strip().lower()
    if user and user != src.account:
        raise C.SourceError(f"stored mail file belongs to {user}, not the source account {src.account}")
    seen = set(state.get("seen") or [])
    all_ids, msgs = [], []
    for m in d.get("mails") or []:
        mid = str(m.get("id") or "").strip() if isinstance(m, dict) else ""
        if not mid:
            continue
        all_ids.append(mid)
        if mid not in seen:
            msgs.append(_msg(src, ctx, rel, m))
    msgs.sort(key=lambda x: x.sent_at)
    return C.Batch(msgs, {"seen": sorted(set(all_ids))})      # ids rotated out of the store need not be remembered


def _msg(src: C.Source, ctx: C.Ctx, rel: str, m: dict) -> C.Msg:
    frm = str(m.get("from_addr") or "").strip().lower()
    name = str(m.get("from") or "").strip()
    sent = C.parse_time(m.get("sent_at"), C.parse_time(m.get("published"), C.parse_time(m.get("stored_at"), ctx.now)))
    mid = str(m["id"]).strip()
    return C.Msg(ext_id=mid, sent_at=sent, thread=C.subject_thread(str(m.get("title") or "")),
                 sender=f"{name} <{frm}>" if name and name.lower() != frm else frm, sender_actor=ctx.mail_actor(frm),
                 participants=(frm, src.account), subject=str(m.get("title") or ""),
                 body=str(m.get("text") or m.get("excerpt") or ""),
                 ref={"store": rel, "id": mid})          # ⛔ no web link from the stored mail: it may hold signatures / access tokens
