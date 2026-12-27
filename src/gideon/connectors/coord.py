# -*- coding: utf-8 -*-
"""Coordinator capabilities: backlog.* / queue.* / dispatch.status, thin wrappers over `gideon.coord.ops` (the single
implementation of all rules). Read-back after writing the DB / queue file is done by each verify; an internal ops failure
(CoordError) = failure before the side effect -> BeforeEffectError.
Exception messages stay Chinese: they are relayed verbatim into the owner's Feishu replies."""
from __future__ import annotations

from .. import config as C
from ..coord import ops
from ..core.executor import BeforeEffectError, ReadbackError


def _bl(ctx):
    bl = getattr(ctx, "backlog", None)
    if bl is not None:
        return bl
    from ..dev.backlog import Backlog
    return Backlog()


def _ids(s) -> list[str]:
    return ops.GB_RE.findall(str(s or ""))


OWNER = "alex"


def _owner(ctx) -> None:
    """Coordinator capabilities (backlog / dispatch queue) are owner-only: the gateway exposes enabled capabilities to other
    registered users, so the check lives here."""
    if getattr(ctx, "actor", None) != OWNER:
        raise BeforeEffectError("协调类能力(排期 / 派活队列)只有 Alex 能用")


def _guard(fn):
    try:
        return fn()
    except ops.ReadbackError:
        raise                       # written but read-back mismatch = outcome unknown, not "not done" (executor records unknown; ⛔ no rerun)
    except ops.CoordError as e:
        raise BeforeEffectError(str(e)) from None


def backlog_list(params, ctx):
    _owner(ctx)
    r = ops.list_items(_bl(ctx), priority=str(params.get("priority") or ""), status=str(params.get("status") or ""))
    return {"total": r["total"], "ids": r["numbered"], "text": r["text"]}


def backlog_show(params, ctx):
    _owner(ctx)
    return _guard(lambda: ops.show(_bl(ctx), str(params["id"])))


def backlog_search(params, ctx):
    _owner(ctx)
    return _guard(lambda: ops.search(_bl(ctx), str(params["q"]), with_done=bool(params.get("with_done"))))


def _topic(ctx) -> str:
    """Which topic this call came from (the origin the Feishu bot carries; decided by code, ⛔ not filled by the model)."""
    o = getattr(ctx, "origin", None) or {}
    return str(o.get("root_id") or o.get("message_id") or "")


def backlog_add(params, ctx):
    _owner(ctx)
    exp, hint = C.registry().resolve_expert(str(params.get("expert") or "gideon-dev"))   # alias normalization; unknown -> return the registry so the model can pick
    if exp is None:
        raise BeforeEffectError(hint)
    bl = _bl(ctx)
    got = _guard(lambda: ops.add(
        bl, title=str(params["title"]), kind=str(params.get("kind") or "feature"), priority=str(params.get("priority") or "P1"),
        expert=exp.id, acceptance=str(params.get("acceptance") or ""),
        notes=str(params.get("notes") or ""), auto=bool(params.get("auto", False)), topic=_topic(ctx),
        distinct_from=str(params.get("distinct_from") or "")))
    it = got.item
    say = got.reused() or f"建了排期 {it.id}「{it.title}」。{got.also()}"
    return {"id": it.id, "title": it.title, "auto": it.auto, "uid": got.uid, "created": got.created,
            "entry": got.entry, "message": say}


def _read_back(ctx, result):
    """Read back from the source of truth only: DB disconnected / unknown outcome propagates; only in the outbox and not yet
    in the DB -> ReadbackError (both mean "the read-back itself failed"; the executor write graph re-reads with backoff).
    ⛔ Do not use `get()`: offline it falls back to an optimistic "cache + outbox" view and would report an unlanded write
    as read back. -> (item, True). Empty uid (file mode) only checks that the item exists."""
    bl = _bl(ctx)
    it = bl.read_back(result["id"])
    uid = result.get("uid") or ""
    landed = bl.op_landed(uid) if uid else True
    if it is None or not landed:     # only in the outbox: in the DB only after resubmit -> read-back error, re-read with backoff, ⛔ not "no effect"
        raise ReadbackError(f"{result['id']} 这次操作还在 outbox,库里没有(补交后再读)")
    return it, landed


def verify_add(params, result, ctx):
    it, landed = _read_back(ctx, result)
    created = result.get("created", True)
    if created:
        ok = it.title == result["title"] and it.status == "open"
    else:                       # deduplicated reuse: that item exists and the appended note (if any) is really in the DB
        ok = (not result.get("entry") or result["entry"] in it.log) and (not result.get("auto") or it.auto)
    return landed and ok, {"status": it.status, "op_landed": landed, "created": created}


def _note_like(verb):
    def h(params, ctx):
        _owner(ctx)
        bl = _bl(ctx)
        it = _guard(lambda: ops.transition(bl, str(params["id"]), verb, str(params.get("text") or "") or ("重开" if verb == "reopen" else "")))
        return {"id": it.id, "status": it.status, "verb": verb, "entry": it.log[-1], "uid": getattr(bl, "last_uid", "")}
    return h


backlog_note, backlog_reopen, backlog_drop = _note_like("note"), _note_like("reopen"), _note_like("drop")


def verify_transition(params, result, ctx):
    it, landed = _read_back(ctx, result)
    want = {"reopen": "open", "drop": "dropped"}.get(result["verb"])
    # Require *this* log entry (timestamp + verb: reason) in the DB plus the uid landed; ⛔ checking only that the last entry
    # starts with the verb would let an older note stand in for one that never landed
    seen = result.get("entry") in it.log
    return landed and seen and (it.status == want if want else True), {"status": it.status, "op_landed": landed, "entry_seen": seen}


def queue_status(params, ctx):
    _owner(ctx)
    return ops.queue_status(_bl(ctx))


def queue_add(params, ctx):
    _owner(ctx)
    r = _guard(lambda: ops.queue_add(_bl(ctx), _ids(params["ids"]), only_open=bool(params.get("only_open"))))
    return {"queued": r.queued, "skipped": r.skipped}


def queue_insert_after(params, ctx):
    _owner(ctx)
    raw = str(params["after"]).strip()
    after = [ops.FRONT] if raw == ops.FRONT else _ids(raw)
    if len(after) != 1:
        raise BeforeEffectError("after 要恰好一个排期号(或 front = 插到最前)")
    r = _guard(lambda: ops.queue_add(_bl(ctx), _ids(params["ids"]), after=after[0]))
    return {"queued": r.queued, "skipped": r.skipped, "after": after[0]}


def verify_queue(params, result, ctx):
    now = ops.order_ids()          # read back on the dispatch machine (others go via ssh)
    ok = all(i in now for i in result["queued"])
    if ok and result.get("after") == ops.FRONT and result["queued"]:
        ok = now.index(result["queued"][0]) == 0
    elif ok and result.get("after") and result["queued"]:
        ok = now.index(result["queued"][0]) > now.index(result["after"])
    return ok, {"order": now[:20]}


def queue_pause(params, ctx):
    _owner(ctx)
    return _guard(lambda: ops.queue_pause(True))


def queue_resume(params, ctx):
    _owner(ctx)
    return _guard(lambda: ops.queue_pause(False))


def verify_pause(params, result, ctx):
    now = ops.paused()
    return now == result["paused"], {"paused": now}


def dispatch_status(params, ctx):
    _owner(ctx)
    return ops.dispatch_status(_bl(ctx))
