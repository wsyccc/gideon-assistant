# -*- coding: utf-8 -*-
"""Address-source gate for the model reading / searching Gmail (manual docs/design/gmail-compose-search.md, "addresses only from sources").

Reason: asked about "mail from our building management", a model passed that name as the sender to `gmail.read_thread` and, when the format check failed, tried made-up addresses one after another.
All criteria are code: an address used as sender must appear **in full** in this turn's prompt (the user's words / thread context) or in results actually fetched this turn;
neither Message-ID nor address, a malformed address, or an unsupported source → not executed, the model is told to search by content instead; an unsupported `gmail.search` sender or
`read_thread` contact is dropped and the call proceeds. Addresses the model filled in itself and echoed back in results don't count as a source (`evidence`).
"""
from __future__ import annotations

import json
import re

from ..connectors.gmail import ADDR_RE, BODY_ADDR_RE

READ, SEARCH = "gmail.read_thread", "gmail.search"
CAPS = (READ, SEARCH)
# Chinese by design: notes handed to the model, part of the prompt that produces the reply.
USE_SEARCH = ("现在就改用 gmail.search 按内容搜:topic = 事情的英文关键词,terms = 身份词 / 机构名(可不给);"
              "读结果里的 message_id。⛔ 换个地址再试,⛔ 向他要发件人邮箱。")
DROPPED = "sender「{}」不是他说过、也不是查到过的邮箱,已去掉,按内容搜。"
CONTACT_DROPPED = "contact「{}」不是他说过、也不是查到过的邮箱,已去掉。"


def _known(address: str, sources: list[str]) -> bool:
    want = address.lower()
    return any(want == a for s in sources for a in _addresses(s or ""))


def _addresses(text: str):
    """Full addresses in a text. BODY_ADDR_RE: ⛔ don't take the tail of o'connor@ as another address; a leading single quote counts as a quote only when paired."""
    for m in BODY_ADDR_RE.finditer(text):
        a = m.group(0)
        if a.startswith("'") and text[m.end():m.end() + 1] == "'":
            a = a[1:]
        yield a.lower()


def evidence(args, result) -> str:
    """The part of a lookup result usable as a source: addresses the model itself put in the arguments (echoed search terms, "x@y not found") are removed."""
    out = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    if isinstance(args, str):               # undo JSON escapes first (\u0040 and the like), then match addresses
        try:
            args = json.loads(args)
        except ValueError:
            pass
    asked = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, default=str)
    for m in ADDR_RE.finditer(asked):
        out = re.sub(re.escape(m.group(0)), "", out, flags=re.I)
    return out


def check(cid: str, args: dict, sources: list[str]) -> tuple[dict, str, str]:
    """→ (arguments actually executed, refusal reason ("" = allowed), note appended for the model)."""
    if cid == SEARCH:
        sender = str(args.get("sender") or "").strip()
        if not sender or (ADDR_RE.fullmatch(sender) and _known(sender, sources)):
            return args, "", ""
        return {k: v for k, v in args.items() if k != "sender"}, "", DROPPED.format(sender[:60])
    mid, address = str(args.get("message_id") or "").strip(), str(args.get("address") or "").strip()
    if address and not (ADDR_RE.fullmatch(address) and _known(address, sources)):
        if not mid:
            return args, f"没读:「{address[:60]}」不是他说过、也不是查到过的邮箱。{USE_SEARCH}", ""
        args = {k: v for k, v in args.items() if k != "address"}
    elif not (mid or address):
        return args, f"没读:没有 Message-ID,也没有邮箱。{USE_SEARCH}", ""
    contact = str(args.get("contact") or "").strip()
    if contact and not (ADDR_RE.fullmatch(contact) and _known(contact, sources)):
        return {k: v for k, v in args.items() if k != "contact"}, "", CONTACT_DROPPED.format(contact[:60])
    return args, "", ""


def guarded(read_fn, sources: list[str], pinned):
    """Reads run by the escalation tier pass the same gate (it calls the executor directly, not via `agent.handle`); capabilities with code-pinned arguments excepted."""
    def read(cap: str, params: dict):
        if cap in CAPS and cap not in pinned:
            params, refuse, _ = check(cap, params, sources)
            if refuse:
                raise ValueError(refuse)
        got = read_fn(cap, params)
        sources.append(evidence(params, got))
        return got
    return read
