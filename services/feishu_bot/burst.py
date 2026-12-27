# -*- coding: utf-8 -*-
"""Burst merging: several messages sent back-to-back in one topic are combined after a quiet window into one request, understood together, answered once.

- `Burst`: buffers messages per topic; flushes only after QUIET_S seconds with no new message in the topic, split by key (in groups = topic|speaker) into consecutive runs, each handed to
  `submit(merged event)`. A new message arriving mid-generation marks the topic's in-flight batch "void" (not sent, not marked read) and folds it into the new batch, so only one reply goes out.
- Confirm / cancel words (`add(..., solo=True)`): never buffered. Pending messages in the same topic are flushed first, then this one is submitted on its own immediately;
  earlier buffered / in-flight batches are finalized and not tracked as in-flight (later messages cannot void them or reorder them after the confirm word; it does not void the in-flight batch either). Otherwise a follow-up within 6 s of "做" ("do") would be merged into a numbered draft and is_confirm would miss it.
- `merge_events`: many -> one event (text is the numbered merged draft, message_id is the last one, merged_ids lists all).
- `edit_hint` / `is_edit`: edit requests ("don't say X" / "change to Y") are detected in code; the prompt adds "change only the named part, keep the rest, end with one line saying what changed".
"""
from __future__ import annotations

import re
import threading

QUIET_S = 6.0
# Edit-request keywords and the edit-rules prompt fragment (Chinese by design: parses / instructs on family chat).
EDIT_RE = re.compile(r"不要说|别说|不要写|别写|不用说|改成|改为|换成|去掉|删掉|不是.{1,12}(?:是|而是)|改一下|改下|再改")

EDIT_RULES = ("【改稿规则(系统判定这是改稿)】只改 Alex 点名的那一处,其余内容、语气、结构原样保留;"
              "⛔ 不要把整类内容删掉(例:只说「不要说今早发烧」就只去掉那一句,其余的症状 / 日期照留);"
              "回复末尾单独一行「改动:…」说清楚改了哪里。")


def is_edit(text: str) -> bool:
    return bool(EDIT_RE.search(text or ""))


def edit_hint(text: str) -> str:
    return EDIT_RULES if is_edit(text) else ""


def merge_events(evs: list[dict]) -> dict:
    """Merge in arrival order; a single event is returned as-is (plus merged_ids)."""
    last = dict(evs[-1])
    last["merged_ids"] = [e["message_id"] for e in evs]
    got = [e["recv_ts"] for e in evs if e.get("recv_ts") is not None]
    if got:                          # Batch takes the earliest receive time: if any message predates delivery, the new version counts as unseen.
        last["recv_ts"] = min(got)
        last["last_recv_ts"] = max(got)   # time of this batch's last message: orders which thread / DM results go back to
    if len(evs) == 1:
        return last
    # In groups each message has its own @-mentions (turnintake.observe requires every message to @Elsa for "addressed"; never look only at the last); mention_ids is the union.
    # Image-only batches must aggregate too: doing this after the image-only early return would judge the group only by the last image's @.
    # File messages cannot carry an @: ⛔ let one make the @Elsa sentence in the same batch count as not addressed
    said = [e for e in evs if e.get("msg_type") != "file" or str(e.get("text") or "").strip()] or evs
    last["part_mention_ids"] = [list(e.get("mention_ids") or ()) for e in said]
    last["mention_ids"] = list(dict.fromkeys(i for p in last["part_mention_ids"] for i in p))
    last["part_reply_to"] = [e.get("parent_id") or "" for e in evs]   # what each message replies to (deciding a conflict card in a group needs every one to reply to it)
    last["images"] = [x for e in evs for x in e.get("images") or ()]   # One-line resale: carry every message's photos in the batch (in order).
    if any(e.get("files") for e in evs):
        last["files"] = [x for e in evs for x in e.get("files") or ()]
    if not any(str(e.get("text") or "").strip() for e in evs):    # Images only: there is no text; never synthesize the "sent N messages" preamble as if it were text.
        last["parts"] = [e.get("text") or "" for e in evs]
        return last
    lines = [f"{i}. {e['text']}" for i, e in enumerate(evs, 1)]
    # Merged-draft preamble is model-facing context next to Chinese chat (Chinese by design; other modules match "连发了" = "sent several").
    last["text"] = (f"(连发了 {len(evs)} 条,按先后顺序是同一件事:后面的是对前面的补充 / 更正,合起来理解后只回复一次)\n"
                    + "\n".join(lines))
    last["parts"] = [e["text"] for e in evs]
    if last.get("msg_type") not in ("text", "post") and any(str(e.get("text") or "").strip() for e in evs[:-1]):
        last["msg_type"] = "post"        # Text then images: the merged batch has text, so take the text+image path (never reject the earlier text as image-only).
    return last


def scope(key: str) -> str:
    """Topic part of a buffer key: group keys are "topic|speaker" (listener.burst_key); DM keys are just the topic (message ids contain no |)."""
    return key.split("|", 1)[0]


def _runs(held: list[tuple[str, dict]]) -> list[tuple[str, list[dict]]]:
    """Split in arrival order into consecutive runs of the same key (in groups = same speaker): identities never mix and cross-speaker order is preserved."""
    runs: list[tuple[str, list[dict]]] = []
    for k, e in held:
        if runs and runs[-1][0] == k:
            runs[-1][1].append(e)
        else:
            runs.append((k, [e]))
    return runs


class Burst:
    """Timers, voiding and barriers are per topic (`scope`); on flush, split by key (groups: topic|speaker) into consecutive runs submitted in order --
    per-speaker timers in groups would let later messages flush first and earlier edits take effect last."""

    def __init__(self, submit, *, quiet_s: float = QUIET_S, timer=threading.Timer):
        self.submit, self.quiet_s, self._timer = submit, quiet_s, timer
        self._lock = threading.Lock()
        self._pending: dict[str, list[tuple[str, dict]]] = {}           # topic -> [(key, event)] in arrival order
        self._timers: dict = {}                                          # topic -> timer
        self._inflight: dict[str, tuple[list[tuple[str, dict]], dict]] = {}   # topic -> (everything submitted, void flag)
        self._seq = 0
        self._out: dict[str, int] = {}       # topic -> batches submitted but not done (for busy)
        self._tok: dict[str, int] = {}       # topic -> current timer token: a cancelled callback already waiting on the lock recognizes itself as stale
        self._private_order: dict[str, object] = {}

    def _record_private_order(self, ev: dict) -> dict:
        """Record DM arrival order under the lock, so the latest message can hold a compound publish for confirmation even if the user opened another topic."""
        sender = ev.get("sender")
        if ev.get("chat_type") != "p2p" or not sender:
            return ev
        order = self._private_order[sender] = object()
        return {**ev, "_private_order": order}

    def add(self, key: str, ev: dict, *, solo: bool = False, pre=None) -> None:
        """pre() runs first under the lock (listener persists its marker) -- marking and buffering are atomic with respect to card claims."""
        if solo:
            self._solo(key, ev, pre)
            return
        with self._lock:
            if pre:
                pre()
            sc = scope(key)
            infl = self._inflight.pop(sc, None)
            lst = self._pending.setdefault(sc, [])
            if infl:                         # New message during generation: void this topic's in-flight draft and fold those messages back (ahead of the new one).
                infl[1]["cancelled"] = True
                lst[:0] = infl[0]
            lst.append((key, self._record_private_order(ev)))
            t = self._timers.pop(sc, None)
            if t:
                t.cancel()
            self._seq += 1
            t = self._timer(self.quiet_s, self._fire, args=(sc, self._seq))
            t.daemon = True
            self._timers[sc], self._tok[sc] = t, self._seq
            t.start()

    def _solo(self, key: str, ev: dict, pre=None) -> None:
        """A confirm word is a barrier for the whole topic: earlier buffered / in-flight batches are finalized and flushed first -- never voided by later messages or reordered after the confirm word;
        otherwise A's just-sent edit could still be buffering while B's "做" executes the old action."""
        with self._lock:
            if pre:
                pre()
            sc = scope(key)
            t = self._timers.pop(sc, None)
            if t:
                t.cancel()
            self._tok.pop(sc, None)
            self._inflight.pop(sc, None)
            for k, evs in _runs(self._pending.pop(sc, None) or []) + [(key, [self._record_private_order(ev)])]:
                batch = merge_events(evs)
                batch["cancelled"] = lambda: False
                self._put(k, batch)          # Flush buffered first; enqueue under the lock + single-thread pool guarantees they are processed first.

    def _put(self, key: str, batch: dict, flag: dict | None = None) -> None:
        """Called with the lock held."""
        sc = scope(key)
        guard = flag if flag is not None else {}
        order = batch.pop("_private_order", None)
        sender = batch.get("sender")
        batch["seal_preview"] = lambda preview: self._seal(sc, guard, preview, sender=sender, order=order)
        batch["busy"] = self.busy             # while processing, asks "is another thread still unfinished" (for send-mail confirmation)
        self._out[sc] = self._out.get(sc, 0) + 1
        self.submit(key, batch)

    def busy(self, thread: str | None = None) -> bool:
        """True if this topic (None = any topic) still has buffered or submitted-but-unfinished messages.
        Per topic: a slow model generation in another topic must not block this card."""
        with self._lock:
            return self._busy(thread)

    def _busy(self, thread: str | tuple | None) -> bool:
        if isinstance(thread, tuple):          # busy if either of the two threads is busy; group batch keys carry the speaker ("thread|person")
            keys = {k for k in (*self._pending, *self._out) for t in thread if k == t or str(k).startswith(f"{t}|")}
            return any(bool(self._pending.get(k)) or self._out.get(k, 0) > 0 for k in keys)
        if thread is None:
            return bool(self._pending) or any(self._out.values())
        return bool(self._pending.get(thread)) or self._out.get(thread, 0) > 0

    def when_idle(self, thread: str | None, fn):
        """Run fn (card claim) under the lock only if the topic is idle -> (True, fn()); busy -> (False, None).
        Check and claim are atomic: no new same-topic message can slip in between. fn must not call back into this object or touch the network (local claim only)."""
        with self._lock:
            if self._busy(thread):
                return False, None
            return True, fn()

    def _fire(self, sc: str, tok: int | None = None) -> None:
        with self._lock:
            if tok is not None and self._tok.get(sc) != tok:
                return                       # Cancelled / replaced by a newer timer: never take the newly buffered messages and flush early.
            self._tok.pop(sc, None)
            self._timers.pop(sc, None)
            held = self._pending.pop(sc, None)
            if not held:
                return
            flag = {"cancelled": False}
            self._inflight[sc] = (held, flag)
            for k, evs in _runs(held):
                merged = merge_events(evs)
                merged["cancelled"] = lambda: flag["cancelled"]
                merged["seal"] = lambda: self._seal(sc, flag)
                self._put(k, merged, flag)   # Submit under the lock (submit only enqueues, never blocks): no confirm word can slip between in-flight registration and enqueue, so ordering is reliable.

    def _seal(self, scope_id: str, flag: dict, preview: str = "", *, sender=None, order=None) -> bool:
        """Lock the about-to-submit action in arrival order. If a newer message arrived first, the old batch stays void."""
        with self._lock:
            if (flag.get("cancelled") or (order is not None and self._private_order.get(sender) is not order)
                    or (preview and preview != scope_id and self._busy(preview))):
                return False
            current = self._inflight.get(scope_id)
            if current and current[1] is flag:
                self._inflight.pop(scope_id)
            return True

    def done(self, key: str, merged: dict) -> None:
        """Called once per submitted batch when done (voided ones too); when the topic's last run finishes un-voided, clear the in-flight record."""
        with self._lock:
            sc = scope(key)
            n = self._out.get(sc, 0) - 1
            if n > 0:
                self._out[sc] = n
            else:
                self._out.pop(sc, None)
            cur = self._inflight.get(sc)
            if cur and not cur[1]["cancelled"] and cur[0][-1][1]["message_id"] == merged["message_id"]:
                self._inflight.pop(sc, None)
