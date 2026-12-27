# -*- coding: utf-8 -*-
"""PushFlow, the flow graph of `notify.owner_push` (guide docs/design/notify-flow.md).

The executor handler `connectors/notify.py::owner_push` is a thin entry: it injects the Bark send and same-text dedup functions and runs this graph.
Exit gate (category + plain language) → dedup → session gate (dev session dry-run / 1 real push per session; 24h same-text dedup) → [Bark direct | Lark exit]
→ Lark: [failed before sending → Bark fallback | sent / unknown → Bark copy] → single closing node `finish` (result / exception).

- The Lark exit is itself the subgraph `notifydeliver.DeliverFlow` (route / first message / continuations / verbatim read-back / urgent / topic registration), invoked in node `feishu` through `notifyfeishu.deliver`.
- Unknown outcomes (first message delivered, a continuation failed, etc.) are not raised early: a configured Bark copy still goes, then `finish` reports RemoteOutcomeUnknown.
- Semantics of dedup / session gate and past review conclusions: docs/design/notify-dedup.md; functions moved here from connectors/notify.py, which re-exports them.
- No checkpointer: one push = one executor call (receipt + request_id handle replay); never rerun side effects through the graph.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, TypedDict

from . import notifycat, notifyfeishu, plainout
from .adapters import flowgraph as FG
from .connectors._remote import RemoteOutcomeUnknown
from .core.executor import DISPATCH_SESSION_ENV, BeforeEffectError

FLOW = "notify-push"
CAP_ID = "notify.owner_push"
#: the same content (title + body identical) is really pushed only once within this window; after it counts as new.
DEDUP_WINDOW = timedelta(hours=24)
#: how far back `_session_attempted` looks (relay resumes / rate-limit backoff can take hours or days; tiny table, 30 days, see notify-dedup.md).
SESSION_LOOKBACK = timedelta(days=30)
#: executor write-flow phases where the handler was already called (`core/writeflow.py`): before prepare = still queued for the capability lock, never sent.
_EFFECT_PHASES = ("effect", "readback", "handover", "wait", "done")


# ———— dedup / session gate (formerly in connectors/notify.py, same semantics + three fixes) ————

def _now_utc(ctx) -> datetime:
    now_fn = getattr(ctx, "now", None)
    n = now_fn() if callable(now_fn) else datetime.now(timezone.utc)
    return (n if n.tzinfo else n.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _cutoff_iso(ctx, window: timedelta) -> str:
    return (_now_utc(ctx) - window).isoformat(timespec="seconds")


def _is_real_send(r) -> bool:
    """Whether this receipt is a real push call: succeeded / unknown / running and not short-circuited by dedup (`deduped=True` receipts don't extend the 24h window;
    running counts too: killed after the push was accepted but before the receipt was written stays running, see notify-dedup.md)."""
    return r.status in ("succeeded", "unknown", "running") \
        and not (isinstance(r.result, dict) and r.result.get("deduped"))


def _recent_duplicate(ctx, title: str, body: str, to: str = "", category: str | None = None, reply_to: str = "",
                      skip_categories=(), want=None):
    """Whether the same message was really pushed within `DEDUP_WINDOW` (persistent receipts in `ctx.store`; this call's own running receipt excluded).
    category: verbatim-relay categories only match receipts of the same category; skip_categories: ordinary requests must not be suppressed by old receipts of those (= verbatim) categories
    (a relayed DM is a verbatim command for Alex alone, not the same thing as an ordinary Bark / group notice with the same text).
    A running receipt of a verbatim category counts only once the handler was called (phase reached effect): one still queued for the send lock does not
    (if it then fails, neither goes out), one whose process died while sending does (else the same text is resent before the receipt recovers).
    want: an extra receipt filter (the pre-DM-fallback duplicate check only counts real DMs to that person)."""
    store = getattr(ctx, "store", None)
    if store is None:
        return None
    self_rid = getattr(ctx, "request_id", None)
    cutoff = _cutoff_iso(ctx, DEDUP_WINDOW)
    for r in store.recent_for_capability(CAP_ID, since_iso=cutoff):
        if r.request_id == self_rid:
            continue
        rcat = r.params.get("category")
        if (category is None and rcat and rcat in skip_categories) or (want is not None and not want(r)):
            continue
        if _is_real_send(r) and r.params.get("title") == title and (r.params.get("body") or "") == body \
                and (r.params.get("to") or "") == to and _same_place(r, reply_to) \
                and (category is None or (rcat == category
                                          and (r.status != "running" or getattr(r, "phase", None) in _EFFECT_PHASES))):
            return r
    return None


def _via(r) -> str:
    """Where a push receipt actually went: delivered via=thread → thread; other deliveries → dm; no delivery list → "" (unknown)."""
    res = r.result if isinstance(r.result, dict) else {}
    ds = [d for d in res.get("deliveries") or [] if isinstance(d, dict)]
    return ("thread" if any(d.get("via") == "thread" for d in ds) else "dm") if ds else ""


def _same_place(r, reply_to) -> bool:
    """Dedup only matches the same destination: another message of the same topic as anchor is still the same place; a topic was given but it fell back to DM = DM.
    A topic was given and the destination is unknown: unknown outcomes are treated as the same place (never send again elsewhere); running ones (queued for the lock) only match the same topic
    (a same-text request queued for another topic must not suppress this reply: if it then fails, neither side gets it)."""
    from .replyto import clean, same_topic
    prev = clean(r.params.get("reply_to")) if r.params.get("reply_to") else None
    via = _via(r)
    cur = clean(reply_to) if reply_to else None
    if prev and not via:
        return bool(cur) and same_topic(prev, cur) if r.status == "running" else True
    if prev and via != "thread":
        prev = None                     # last reply was refused / never was a reply, actually sent as DM
    if not prev or not cur:
        return not prev and not cur
    return same_topic(prev, cur)


def _session_attempted(ctx, sid: str) -> bool:
    """Whether this dispatch session already attempted a real push: the separate `capability_attempts` table (written before the push, counts even after a crash)."""
    store = getattr(ctx, "store", None)
    if store is None:
        return False
    return store.count_attempts(CAP_ID, sid, since_iso=_cutoff_iso(ctx, SESSION_LOOKBACK)) >= 1


def _receipt_mids(r) -> list:
    """When deduped, return the original Lark message_id (the relay entry uses it to conclude "delivered"); empty for Bark / none."""
    res = r.result if isinstance(r.result, dict) else {}
    return [d.get("message_id") for d in (res.get("deliveries") or []) if isinstance(d, dict) and d.get("message_id")]


def _bark_outcome_unknown(r: dict) -> bool:
    """Which non-accepted Bark results are really "unknown": definite failure is only 200 with a wrong code, or 4xx (except 408);
    no response, 5xx, other 2xx/3xx and 408 are unknown."""
    st = r.get("status")
    if not isinstance(st, int):
        return True
    return not (st == 200 or (400 <= st < 500 and st != 408))


def _parse_images(raw) -> list:
    """images param = JSON `[[path, caption], …]` (paths on this machine); unparsable is refused, images are never dropped silently."""
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return [(str(p), str(c)) for p, c in v]
    except (ValueError, TypeError):
        raise BeforeEffectError("images param is not JSON [[path, caption], ...]") from None


def _parse_files(raw) -> list:
    """evidence_files param = JSON `[path, …]` (paths on this machine); unparsable is refused, evidence is never dropped silently."""
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except ValueError:
        v = None
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise BeforeEffectError("evidence_files param is not JSON [path, ...]")
    return v


def _dedup_out(dup) -> dict:
    res = dup.result if isinstance(dup.result, dict) else {}
    return {"ok": True, "deduped": True, "dedup_of": dup.request_id, "dedup_status": dup.status,
            **({"dedup_channel": res["channel"]} if res.get("channel") == "bark-fallback" else {}),
            "message_ids": _receipt_mids(dup), "dedup_via": _via(dup),
            "note": "same title+body already pushed within 24h, not re-pushed (to re-push: force=true, recorded)"}


# ———— graph ————

class PState(TypedDict, total=False):
    params: dict
    ctx: Any
    bark: Callable                # Bark send (connectors/notify.py::send, injected)
    dedup: Callable               # same-text dedup query (connectors/notify.py::_recent_duplicate, injected)
    cat: Any
    table: Any
    title: str
    body: str
    level: str
    sid: str
    real: bool
    dup: Any
    verdict: str                  # session gate: dry_run / used / deduped / bark / feishu
    res: Any                      # Lark exit Result
    feishu_err: str               # Lark failed before sending (NotifyBefore)
    unknown: Any                  # Lark outcome unknown (NotifyUnknown)
    also: dict                    # result of the Bark copy
    out: dict
    err: Exception


def gate(s: PState) -> dict:
    """Exit gate: category lookup (tier / destination all in config/notify.toml); every body passes the plain-language gate (except verbatim-relay categories)."""
    p = s["params"]
    title, body, level, cat, table = p["title"], p.get("body") or "", p.get("level") or "passive", None, None
    if p.get("category"):
        try:
            table = notifycat.load()
            cat = notifycat.get(p["category"])
        except notifycat.NotifyConfigError as e:
            return {"err": BeforeEffectError(str(e))}
        level = cat.bark_level
    if not (cat and cat.verbatim):      # Elsa bot categories = family content, also block "not an issue / not a failure"
        body = plainout.gate(body, title=title, family=bool(cat and cat.bot == "elsa"))
    return {"title": title, "body": body, "level": level, "cat": cat, "table": table}


def dedup(s: PState) -> dict:
    """24h same-text dedup read-back (persistent receipts). Only categories that reply in thread distinguish topics (criterion same as the exit's `notifyfeishu.thread_target`)."""
    p, cat = s["params"], s.get("cat")
    try:
        rt_honored = bool(cat and p.get("reply_to") and notifyfeishu.thread_target(
            p.get("reply_to"), cat, s["table"].bots[cat.bot], _parse_images(p.get("images")))[0])
    except BeforeEffectError as e:
        return {"err": e}
    dup = s["dedup"](s["ctx"], s["title"], s["body"], p.get("to") or "", **_dedup_kw(s),
                     reply_to=(p.get("reply_to") or "") if rt_honored else "")
    return {"dup": dup}


def session(s: PState) -> dict:
    """Session gate: dev sessions (GIDEON_DISPATCH_SESSION) default to dry-run, real=true allowed once per session;
    same text really pushed within 24h → not re-pushed (force is recorded); the attempt is persisted before a real push (counts either way)."""
    p, ctx, dup = s["params"], s["ctx"], s.get("dup")
    sid, real = os.environ.get(DISPATCH_SESSION_ENV) or "", bool(p.get("real"))
    if sid and not real:
        note = f"same content already pushed within 24h (receipt {dup.request_id})" if dup else "no identical content within 24h"
        return {"verdict": "dry_run", "err": BeforeEffectError(
            "dry-run (dev sessions do not really push Bark; live verification must not disturb Alex): would push - "
            f"title={s['title']!r} body={s['body']!r} level={s['level']!r}; dedup readback: {note}. "
            "To verify the push chain itself pass real=true (allowed once per dispatch session; a second one is refused and pointed back at this dry-run).")}
    if sid and _session_attempted(ctx, sid):
        return {"verdict": "used", "err": BeforeEffectError(
            "This dev session already did one real Bark push (limit 1 per session) - refused. "
            "Keep verifying with the default dry-run (without real=true) to see what would be pushed.")}
    if dup and not p.get("force"):
        return {"verdict": "deduped", "out": _dedup_out(dup)}
    if sid and getattr(ctx, "store", None) is not None:
        ctx.store.mark_attempt(CAP_ID, sid)
    cat, table = s.get("cat"), s.get("table")
    return {"verdict": "feishu" if cat and table.mode_for(cat) == "feishu" else "bark", "sid": sid, "real": real}


def bark(s: PState) -> dict:
    """Bark direct (mode=bark or no category): non-acceptance is split into "definitely not accepted" (failed) and "don't know" (unknown)."""
    cat = s.get("cat")
    try:
        r = s["bark"](s["ctx"], s["title"], s["body"], level=s["level"], group=(cat.expert if cat else "gideon"))
    except (BeforeEffectError, RemoteOutcomeUnknown) as e:
        return {"err": e}
    if not r.get("ok"):
        if _bark_outcome_unknown(r):
            return {"err": RemoteOutcomeUnknown(f"Bark request got no response, outcome unknown (may have been accepted): {r}")}
        return {"err": BeforeEffectError(f"Bark did not accept: {r}")}
    return {"out": {**r, "category": cat.id, "tier": cat.tier, "expert": cat.expert} if cat else r}


def feishu(s: PState) -> dict:
    """Lark exit subgraph (`notifyfeishu.deliver` → DeliverFlow). Before falling back to DM after a failed reply, re-check same text against DMs."""
    from .config import registry
    p, ctx, cat, title, body = s["params"], s["ctx"], s["cat"], s["title"], s["body"]
    try:
        images, files = _parse_images(p.get("images")), _parse_files(p.get("evidence_files"))
    except BeforeEffectError as e:
        return {"err": e}
    rid = getattr(ctx, "request_id", None) or f"push-{cat.id}-{abs(hash((title, body)))}"

    def dm_dup(actor):
        """Only earlier same-text receipts really DMed to actor count (group / dedicated group / Bark don't count as "DMed"); force skips the check (Alex explicitly asked to resend).
        Check + send cannot interleave with another same-text request on this machine: write capabilities are serialized by the executor capability lock (`_lock(cap.id)` in `Executor.execute`)."""
        if p.get("force"):
            return None
        r = s["dedup"](ctx, title, body, p.get("to") or "", **_dedup_kw(s), reply_to="", want=lambda rec: _dm_to(rec, actor))
        return {"dedup_of": r.request_id, "dedup_status": r.status, "message_ids": _receipt_mids(r)} if r else None

    try:
        res = notifyfeishu.deliver(cat, s["table"], title=title, body=body, rid=rid, reg=registry(),
                                   service=p.get("service") or "", evidence=p.get("evidence") or "",
                                   images=images, only=[a for a in (p.get("to") or "").split(",") if a],
                                   mail=notifyfeishu.parse_mail(p.get("mail")), klasso=notifyfeishu.parse_klasso(p.get("klasso")),
                                   evidence_files=files, reply_to=p.get("reply_to") or None, dm_dup=dm_dup)
    except notifyfeishu.NotifyRejected as e:       # content / route validation refused: fail as is, no Bark fallback (Bark would truncate / bypass the Elsa-DM-only rule)
        return {"err": BeforeEffectError(str(e))}
    except notifyfeishu.NotifyBefore as e:
        return {"feishu_err": str(e)}
    except notifyfeishu.NotifyUnknown as e:
        return {"unknown": e}
    if res.deduped and not res.deliveries:
        return {"res": res, "out": {**_dedup_out_dm(res.deduped), "channel": "feishu", "category": cat.id}}
    return {"res": res, "out": {"ok": True, "channel": "feishu", "bot": cat.bot, "category": cat.id, "tier": cat.tier,
                                "expert": cat.expert, **res.as_dict()}}


#: a verbatim body may carry the keyed URL of the phone re-authorization page (`…#k=<key>`): Bark goes through Apple push, so the fragment after # is stripped on fallback
_URL_FRAGMENT_RE = re.compile(r"(https?://[^\s#]+)#\S+", re.I)
_KEY_FRAGMENT_RE = re.compile(r"#k=\S+", re.I)          # also strip `#k=` key fragments without a scheme
FALLBACK_BODY_MAX = 1400        # character cap; the Bark node script cuts to 1500 itself
FALLBACK_WIRE_BYTES = 3500      # UTF-8 byte cap of title + body JSON-encoded (non-ASCII kept): APNs payload is 4096 bytes, Chinese is 3 bytes per char and quotes / backslashes grow when escaped, keep headroom
# Chinese by design: text pushed to the owner's phone (cut marker, placeholders, fallback reason lines).
_BARK_CUT = "\n…(已截断,全文在发出这条的那台机器上:bin/gideon receipts)"


def _wire_bytes(title: str, body: str) -> int:
    return len(json.dumps({"title": title[:120], "body": body}, ensure_ascii=False).encode("utf-8"))


def scrub_fragments(text: str) -> str:
    """Strip URL fragments after `#` and `#k=` keys (Bark goes through Apple push; the phone re-authorization page key is in `#k=`)."""
    return _KEY_FRAGMENT_RE.sub("#k=<略>", _URL_FRAGMENT_RE.sub(r"\1#<略>", text))


def bark_view(cat, title: str, body: str, why: str) -> tuple[str, str]:
    """Title and body for a Bark fallback / re-push. Verbatim-relay categories: a first line says why Bark, URL # fragments (keys) stripped,
    over-long is cut and points to the server receipts; other categories unchanged."""
    if not (cat and cat.verbatim):
        return title, body
    title, body = scrub_fragments(title), scrub_fragments(body)
    body = f"[{why}]\n{body}"
    if len(body) > FALLBACK_BODY_MAX or _wire_bytes(title, body) > FALLBACK_WIRE_BYTES:
        body = body[:FALLBACK_BODY_MAX]
        while body and _wire_bytes(title, body + _BARK_CUT) > FALLBACK_WIRE_BYTES:
            body = body[:int(len(body) * 0.9)]          # quote / backslash / newline escaping grows; shrink by real JSON bytes until it fits
        body += _BARK_CUT
    return title, body


def fallback(s: PState) -> dict:
    """Lark sent nothing (failed before sending) → plain-text Bark fallback (no images), no duplicate."""
    cat, e = s["cat"], s["feishu_err"]
    try:
        t, b = bark_view(cat, s["title"], s["body"], "飞书没发出,这是 Bark 兜底")
        r = s["bark"](s["ctx"], t, b, level=s["level"], group=cat.expert)
    except BeforeEffectError as ex:       # no Bark config here / ssh to server failed: fallback not sent either; message says "Bark fallback" (ownerdm logs on it)
        return {"err": BeforeEffectError(f"Feishu send failed ({e}); Bark fallback was not accepted either: {ex}")}
    except RemoteOutcomeUnknown as ex:
        return {"err": RemoteOutcomeUnknown(f"Feishu send failed ({e}); Bark fallback got no response, outcome unknown (may have been accepted): {ex}")}
    if not r.get("ok"):
        if _bark_outcome_unknown(r):
            return {"err": RemoteOutcomeUnknown(f"Feishu send failed ({e}); Bark fallback got no response, outcome unknown (may have been accepted): {r}")}
        return {"err": BeforeEffectError(f"Feishu send failed ({e}); Bark fallback was not accepted either: {r}")}
    return {"out": {**r, "channel": "bark-fallback", "feishu_error": e[:200], "category": cat.id, "tier": cat.tier,
                    "expert": cat.expert}}


def also(s: PState) -> dict:
    """Bark copy (also_bark categories): Lark delivered (or partly / unknown); a Bark failure is only recorded, never fails the whole push (a rerun would push Lark again)."""
    try:
        t, b = bark_view(s["cat"], s["title"], s["body"], "飞书结果不明、可能已送达,这是 Bark 兜底")
        br = s["bark"](s["ctx"], t, b, level=s["level"], group=s["cat"].expert)
        return {"also": {"bark_ok": bool(br.get("ok"))}}
    except (BeforeEffectError, RemoteOutcomeUnknown, OSError) as e:
        return {"also": {"bark_ok": False, "bark_error": type(e).__name__}}


def finish(s: PState) -> dict:
    """The only close: errors / unknown / dedup / success all end here, deciding the final result (force / dispatch_session recorded) or the exception to raise."""
    if s.get("err"):
        return {}
    if s.get("feishu_err") is not None and not s.get("out"):     # Lark failed before sending and no Bark fallback for this category: report not sent
        return {"err": BeforeEffectError(s["feishu_err"])}
    also_r = s.get("also") or {}
    if s.get("unknown") is not None:
        e = s["unknown"]
        word = "fallback" if s.get("cat") and s["cat"].verbatim else "copy"        # a verbatim category's Bark is a fallback (ownerdm logs on it)
        bark_note = f"; Bark {word} {'accepted' if also_r.get('bark_ok') else 'failed'}" if also_r else ""
        return {"err": RemoteOutcomeUnknown(f"{e}; already delivered {e.deliveries}{bark_note}, do not re-run")}
    out = dict(s.get("out") or {})
    if s.get("verdict") == "deduped" or out.get("deduped"):
        return {"out": out}
    out.update(also_r)
    if s["params"].get("force"):
        out["force"] = True
    if s.get("sid") and s.get("real"):
        out["dispatch_session"] = s["sid"]
    return {"out": out}


# ———— routing ————

def after_gate(s: PState) -> str:
    return "bad" if s.get("err") else "ok"


def after_dedup(s: PState) -> str:
    return "bad" if s.get("err") else "ok"


def after_session(s: PState) -> str:
    return s["verdict"]


def _may_bark(s: PState) -> bool:
    """Whether a Bark fallback is allowed: the category sets bark_fallback and the caller didn't restrict recipients to someone other than Alex (Bark only reaches Alex's phone; never
    push a body addressed to someone else to Alex)."""
    only = [a for a in ((s.get("params") or {}).get("to") or "").split(",") if a]
    return bool(s["cat"].bark_fallback) and (not only or "alex" in only)


def after_feishu(s: PState) -> str:
    cat = s["cat"]
    if s.get("err"):
        return "failed"
    if s.get("feishu_err") is not None:
        return "before_bark" if _may_bark(s) else "failed"
    if s.get("out", {}).get("deduped"):
        return "deduped"
    delivered = s.get("res") is not None or bool(getattr(s.get("unknown"), "deliveries", None))
    if s.get("unknown") is not None and cat.verbatim and _may_bark(s) and not delivered:
        return "also_bark"      # verbatim alert: Lark unknown and nothing confirmed delivered → better duplicated than lost, Bark fallback (result still unknown)
    return "also_bark" if cat.also_bark and delivered else "done"


# ———— helpers / entry ————

def _dedup_kw(s: PState) -> dict:
    """Dedup scope: verbatim categories only match the same category; ordinary requests skip old verbatim receipts."""
    cat, table = s.get("cat"), s.get("table")
    if cat and cat.verbatim:
        return {"category": cat.id}
    if table is None:                   # uncategorized Bark pushes must also skip old verbatim receipts
        try:
            table = notifycat.load()
        except notifycat.NotifyConfigError:
            table = None
    skip = tuple(c.id for c in table.categories.values() if c.verbatim) if table is not None else ()
    return {"category": None, "skip_categories": skip} if skip else {"category": None}


def _dm_to(r, actor: str) -> bool:
    """Whether this receipt has a real DM delivery to actor (via starts with dm, to matches)."""
    res = r.result if isinstance(r.result, dict) else {}
    return any(isinstance(d, dict) and d.get("to") == actor and str(d.get("via") or "").startswith("dm")
               for d in res.get("deliveries") or [])


def _dedup_out_dm(hit: dict) -> dict:
    return {"ok": True, "deduped": True, "dedup_of": hit["dedup_of"], "dedup_status": hit.get("dedup_status", ""),
            "message_ids": hit.get("message_ids") or [], "dedup_via": "dm", "thread_error": hit.get("thread_error", ""),
            "note": "replying in the original topic failed; before falling back to DM, the same text had already been DMed within 24h, not resent"}


NODES = {"gate": gate, "dedup": dedup, "session": session, "bark": bark, "feishu": feishu, "fallback": fallback,
         "also": also, "finish": finish}


def build_app():
    return FG.build(PState, NODES, entry="gate", name=FLOW,
                    edges=[("bark", "finish"), ("fallback", "finish"), ("also", "finish"), ("finish", FG.END)],
                    branches={
                        "gate": (after_gate, {"ok": "dedup", "bad": "finish"}),
                        "dedup": (after_dedup, {"ok": "session", "bad": "finish"}),
                        "session": (after_session, {"dry_run": "finish", "used": "finish", "deduped": "finish",
                                                    "bark": "bark", "feishu": "feishu"}),
                        "feishu": (after_feishu, {"before_bark": "fallback", "failed": "finish", "deduped": "finish",
                                                  "also_bark": "also", "done": "finish"}),
                    })


_APP: list = []


def app():
    """The compiled graph (compiled once per process)."""
    if not _APP:
        _APP.append(build_app())
    return _APP[0]


def push(params: dict, ctx, *, bark: Callable, dedup: Callable) -> dict:
    """Run the graph once → handler result; failure before side effects raises BeforeEffectError (failed), uncertainty afterwards raises RemoteOutcomeUnknown (unknown)."""
    final = app().invoke({"params": params, "ctx": ctx, "bark": bark, "dedup": dedup})
    if final.get("err") is not None:
        raise final["err"]
    return final["out"]


def verify(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read-back verdict (executor verify): Lark checks the delivery list + the read-backs; Bark / dedup check ok."""
    if result.get("channel") == "feishu" and not result.get("deduped"):
        ds = result.get("deliveries") or []
        ok = bool(result.get("ok")) and bool(ds) and all(d.get("message_id") for d in ds)
        # dedicated group: read back by id must confirm it is in that group; unreadable / elsewhere = unconfirmed (unknown, never re-run)
        ok = ok and all(d.get("readback") == "ok" for d in ds if d.get("via") == "chat")
        # verbatim relay / thread replies: every entry with readback must be ok
        ok = ok and all(d.get("readback") == "ok" for d in ds if "readback" in d)
        # long bodies sent in parts: each part must read back by id in the first message's thread
        ok = ok and all(d.get("parts_readback") and len(d["parts_readback"]) == len(d["parts"])
                        and all(rb == "ok" for rb in d["parts_readback"]) for d in ds if d.get("parts"))
        return ok, {"message_ids": [d.get("message_id") for d in ds], "urgent": result.get("urgent", ""),
                    "readback": [d["readback"] for d in ds if "readback" in d], "deduped": False,
                    **({"parts": [{"parts": d["parts"], "readback": d.get("parts_readback") or []} for d in ds if d.get("parts")]}
                       if any(d.get("parts") for d in ds) else {})}
    return bool(result.get("ok")), {"server_ack": result.get("code"), "deduped": bool(result.get("deduped"))}
