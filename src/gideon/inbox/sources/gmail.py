# -*- coding: utf-8 -*-
"""Gmail source plugin (see docs/design/inbox-sources/gmail.md): reuses gmail-watch's read-only IMAP (`services/gmail_watch/imapfetch.py`,
readonly select, only UID SEARCH / FETCH BODY.PEEK, app password reaches memory only via the secrets table). Reads All Mail (received + sent); watermark = UIDVALIDITY + last UID.
⛔ Never changes gmail-watch's own seen state; each reads on its own."""
from __future__ import annotations

import re
import sys
from datetime import timedelta

from .. import core as C

MODES = ("poll",)
CAN_REPLY = True
REPLY_VIA = ("gmail.send_reply",)


def _imap():
    root = str(C.ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from services.gmail_watch import imapfetch
    return imapfetch


def _sender(src: C.Source, ctx: C.Ctx, frm: str, sent: bool) -> str | None:
    """From is a registered address of the mailbox owner: needs the \\Sent label to count as sent by the owner (a forged From on incoming mail leaves sender_actor empty); other addresses go by registration."""
    who = ctx.mail_actor(frm)
    if who is not None and who == ctx.owner(src) and not sent:
        return None
    return who


def _imap_date(d) -> str:
    return f"{d.day:02d}-{('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')[d.month - 1]}-{d.year}"


def poll(src: C.Source, state: dict, ctx: C.Ctx) -> C.Batch:
    IM = ctx.deps.get("imap") or _imap()
    if src.account != str(IM.USER).lower():          # the mailbox imapfetch logs in to is hardcoded: another account would file this mail under another source
        raise C.SourceError(f"the gmail plugin can only read {IM.USER} (the mailbox imapfetch logs in to), but the source account is {src.account}")
    box = str(src.opts.get("box") or IM.ALL_MAIL)
    cap = int(src.opts.get("max_per_run", 150))
    try:
        c = IM.connect()
    except IM.MailError as e:
        raise C.SourceError(str(e)) from None
    try:
        uv, nxt = IM.select_inbox(c, box)
        same = state.get("uidvalidity") == uv and state.get("box") == box and state.get("last_uid") is not None
        since = state.get("since") if same else None
        if same and not since:
            uids, last = IM.uids_after(c, int(state["last_uid"])), int(state["last_uid"])
            note = ""
        else:
            # Backfill: until the SINCE batch is fully read over several rounds, every round searches with the same SINCE (⛔ switching to UID last+1:* from round two would also pull in older-dated mail;
            # if the first round finds nothing, last_uid = 0 must not be recorded either, or the next round reads the whole mailbox history)
            if not since:
                since = _imap_date((ctx.now - timedelta(days=int(src.opts.get("backfill_days", 30)))).date())
                note = f"backfilling from {since} ({'no watermark' if not state else 'UIDVALIDITY / mailbox changed'})"
            else:
                note = f"continuing the backfill since {since}"
            last = int(state["last_uid"]) if same else 0
            uids = [u for u in IM.uids_since(c, since) if u > last]
        todo = sorted(uids)[:cap]
        rest = len(uids) - len(todo)
        msgs, bad = [], 0
        for uid in todo:
            try:
                h = IM.fetch_headers(c, uid)
                if h.get("gone"):
                    continue
                b = IM.fetch_body(c, uid)
                if (b or {}).get("gone"):              # deleted / moved after the headers were read: ⛔ an empty-body row would take this dedup key
                    continue
                msgs.append(_msg(src, ctx, box, uv, uid, h, b, sent=_is_sent(c, uid)))
            except IM.MailError:
                raise                                 # connection / FETCH failure: the whole round fails, watermark stays, reread next round
            except Exception as e:                    # this mail cannot be parsed (odd headers etc.): store a placeholder, ⛔ do not block all later mail
                bad += 1
                msgs.append(C.Msg(ext_id=f"uid:{uv}:{uid}", sent_at=ctx.now, subject="(this mail failed to parse)",
                                  body=f"parse failed {type(e).__name__}; see ref for the original",
                                  ref={"imap": src.account, "box": box, "uidvalidity": uv, "uid": uid}))
        if todo:
            new_last = max([last, *todo])
        elif since and not same:
            new_last = max(int(nxt or 1) - 1, 0)      # nothing at all in the backfill window: go incremental from the current end of the mailbox
        else:
            new_last = last
    except IM.MailError as e:
        raise C.SourceError(str(e)) from None
    finally:
        try:
            c.logout()
        except Exception:                    # a failed logout does not affect this round (the connection is done with)
            pass
    if bad:
        note = (note + "; " if note else "") + f"{bad} mails failed to parse, placeholders stored"
    if rest > 0:
        note = (note + "; " if note else "") + f"{rest} more to read next round"
    st = {"uidvalidity": uv, "last_uid": new_last, "box": box}
    if since and rest > 0:
        st["since"] = since                            # backfill not finished: continue with the same SINCE next round
    return C.Batch(msgs, st, note)


_SENT_RE = re.compile(rb"X-GM-LABELS \(([^)]*)\)")


def _is_sent(c, uid: int) -> bool:
    """This mail carries the \\Sent label in Gmail (really sent from this mailbox). Anyone can write a From header, ⛔ a registered address in From alone does not make it the owner's."""
    typ, data = c.uid("FETCH", str(uid), "(X-GM-LABELS)")
    if typ != "OK":
        return False
    raw = b" ".join(d if isinstance(d, bytes) else (d[0] if isinstance(d, tuple) and isinstance(d[0], bytes) else b"")
                    for d in data or ())
    m = _SENT_RE.search(raw)
    return bool(m and re.search(rb'(?i)"?\\\\?Sent"?', m.group(1)))


def _msg(src: C.Source, ctx: C.Ctx, box: str, uv: int, uid: int, h: dict, b: dict, *, sent: bool = False) -> C.Msg:
    frm = (h.get("from_addr") or "").strip().lower()
    name = (h.get("from_name") or "").strip()
    to = [a for a in (h.get("to") or [])] + [a for a in (h.get("cc") or [])]
    mid = (h.get("message_id") or "").strip()
    gm = str(h.get("gm_msgid") or "").strip()
    # The dedup key is Gmail's own global mail id (X-GM-MSGID): Message-ID is assigned by the sender and different mails may collide (bulk sends / broken clients)
    return C.Msg(ext_id=f"gm:{gm}" if gm else (mid or f"uid:{uv}:{uid}"), sent_at=C.parse_time(h.get("date"), ctx.now),
                 thread=C.header_thread(mid, h.get("in_reply_to") or "", h.get("references") or "", h.get("subject") or ""),
                 sender=f"{name} <{frm}>" if name else frm, sender_actor=_sender(src, ctx, frm, sent),
                 participants=tuple([frm, *[str(a).lower() for a in to]]), subject=h.get("subject") or "",
                 body=(b or {}).get("text") or "", attachments=list((b or {}).get("attachments") or []),
                 ref={"imap": src.account, "box": box, "uidvalidity": uv, "uid": uid, "message_id": mid, "gm_msgid": gm})
