# -*- coding: utf-8 -*-
"""The single entry for filing backlog items (spec docs/design/backlog-dedup.md).

Every source (capability `backlog.add`, the system bot's "fix" / plan / decision cards, gap plans, correction reviews, gate gaps, review debt, splitting, CLI)
files through `file`: dedupe first (criteria in `dev.backlogdedup`); on a hit, append this content as a note instead of creating.
Never call `Backlog.add` elsewhere (`tests/test_backlog_single_entry.py` scans the whole repo).
"""
from __future__ import annotations

import fcntl
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass

from ..dev import backlog as B
from ..dev import backlogdb as BD
from ..dev import backlogdedup as DD

STATUS_CN = {"open": "排着队", "doing": "正在做", "blocked": "卡住中", "done": "做完了", "dropped": "撤了"}   # Chinese by design: chat replies


@dataclass
class Filed:
    item: B.Item
    created: bool
    why: str = ""                 # what matched, on reuse
    entry: dict | None = None     # note log entry appended this time (for readback); none appended = None
    related: tuple = ()           # on creation: items that look similar but were not judged the same
    uid: str = ""                 # uid of this write (for readback in DB mode)

    def __getattr__(self, name):          # use as a backlog item (.id / .title / .status / .auto…)
        if name == "item":
            raise AttributeError(name)
        return getattr(self.item, name)

    def reused(self) -> str:
        """Reply to the person on reuse (created → "")."""
        if self.created:
            return ""
        st = STATUS_CN.get(self.item.status, self.item.status)
        tail = ",这次的内容补进它的备注了" if self.entry else ""
        run = ("派活器会自动接手。" if self.item.auto else "它没设自动派。") if self.item.status == "open" else ""
        return f"已有排期 {self.id}「{self.item.title[:60]}」({st};{self.why}){tail},没有另建。{run}"

    def also(self) -> str:
        """Mention similar items on creation."""
        if not (self.created and self.related):
            return ""
        return "相近的在办单:" + "、".join(f"{x.id}「{x.title[:30]}」" for x in self.related) + "。"


def reused_text(it) -> str:
    """Return value of a filing function → reply on reuse; new / old item recognized by replay (plain item) → ""."""
    return it.reused() if isinstance(it, Filed) else ""


def tagged(it, tag: str) -> bool:
    """Does the item carry the caller's source tag (filing note or dedupe append; status ignored: when the same confirmation is resumed, the target may already be done)."""
    return DD.has_tag(DD.history(it), tag)


def unlanded(bl, it, tag: str) -> bool:
    """The view (maybe overlaid with the local outbox) shows this, but the row in the DB lacks it or is not yet auto-dispatch."""
    read = getattr(bl, "read_back", None)
    if read is None or not tagged(it, tag):
        return False
    try:
        got = read(it.id)
    except Exception:  # broad catch on purpose: unreadable counts as not stored
        return True
    return got is None or not tagged(got, tag) or (getattr(it, "auto", False) and not got.auto)


def reuse_uid(it) -> str:
    """uid of the append write on reuse (verify it reached the DB); created → "" (readback by item id)."""
    return it.uid if isinstance(it, Filed) and not it.created else ""


def isolated(items, *, text: str, auto: bool, depends_on=()) -> set[str]:
    """Open items that must not be merged into (a new item is safer than a wrong merge): (1) content needs authorization so the caller did not set auto, but the target would auto-run / is in progress;
    (2) this request has unfinished dependencies the target lacks (merging would let it run before they land)."""
    from . import ops
    # such content may only merge into items already waiting for authorization (not auto, not in progress, not queued, risky themselves)
    held = not auto and bool(ops.risky_text(text))
    queued: set = set()
    if held:
        try:
            queued = set(ops.order_ids())        # items in the hand-ordered queue are dispatched regardless of the auto switch
        except Exception:  # broad catch on purpose: queue unreadable: always create a new item for such content
            queued = {it.id for it in items}
    pending = set(depends_on)          # finished dependencies count too: the dispatcher also holds "done but verification failed" ones
    # items already started may be retried by the dispatcher (backed-off items are not queued and go back to open)
    return {it.id for it in items
            if (held and (it.auto or it.status == "doing" or it.id in queued or not ops.risky(it)
                          or any(str(e.get("text", "")).startswith("start") for e in getattr(it, "log", ()))))
            or (pending and not pending <= set(getattr(it, "depends_on", ())))}


def already(items, tag: str):
    """The caller's own replay check: the item this source already filed / merged into; none → None."""
    return next((it for it in items if tagged(it, tag)), None)


@contextmanager
def _lock():
    """Serialize "check → create" across processes on one machine (two bots + scheduled jobs); if the lock file can't be made, proceed without protection."""
    try:
        d = BD.state_dir() / "backlog"
        d.mkdir(parents=True, exist_ok=True)
        fh = (d / "filing.lock").open("w")
    except OSError:
        yield
        return
    with fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _queueable(item: B.Item, title: str, notes: str, acceptance) -> bool:
    from . import ops
    return item.status == "open" and not item.auto and not ops.risky(item) \
        and not ops.risky_text(" ".join([title, notes, *acceptance]))


def _merge(bl, found: DD.Found, *, title, priority, acceptance, notes, auto, topic, source, merge_note,
           newer_wins, cards=()) -> Filed | None:
    """→ the merge result; target closed elsewhere while writing → None (caller creates a new one)."""
    it = found.item
    # fingerprint includes source and topic: the same words from another topic / source are recorded, not treated as replay
    mark = "查重指纹 " + hashlib.sha256("\n".join([title, *acceptance, notes, topic, source]).encode()).hexdigest()[:8]   # Chinese by design: marker parsed by backlogdedup
    seen = DD.history(it)
    entry, uid = None, ""
    # replay (same content again: resume right after creating, or note already appended) is not appended twice; new content from the same source is
    same = it.title == title and list(it.acceptance) == acceptance and (not notes or notes in (it.notes or "")) \
        and all(not key or key in seen for key in (topic, source))      # new topic / source: record it, don't drop as replay
    if merge_note:                       # caller allows only a pointer note (content must not merge into an item that may auto-dispatch)
        text = "" if merge_note in seen else merge_note
    elif mark in seen or same:           # return that original log entry: readback must verify it is really in the DB (may still be only in the outbox)
        text = ""
        entry = next((e for e in getattr(it, "log", ()) if mark in str(e.get("text", ""))), None)
    else:
        head = f"{DD.MERGE_HEAD} ({found.why}), no new item. {mark}" + (f". {source}" if source else "")
        if newer_wins:
            head += ". This is a newer confirmation: where it conflicts with the item's original content, this wins"
        if topic and topic not in (source or "") and topic not in seen:
            head += f". topic {topic}"
        text = "\n".join(x for x in (head, f"requested again ({priority}): {title}",
                                     f"acceptance: {'; '.join(acceptance)}" if acceptance else "", notes) if x)
    if text:
        it = bl.transition(it.id, "note", text)
        entry, uid = it.log[-1], getattr(bl, "last_uid", "")
        if it.status not in B.ACTIVE:
            return None
    if auto and _queueable(it, title, notes, acceptance):     # original was not auto-dispatch: don't let this confirmation fall through
        try:
            it = bl.transition(it.id, "auto", "reused by dedupe: this source asks for auto-dispatch")
            uid = getattr(bl, "last_uid", "")                 # readback checks the last write
        except B.BacklogError:          # note already written: don't report "nothing done"; the reply says truthfully auto was not set
            pass
    # merge in the feature cards given this time (they decide dispatch and write-gate reading); pointer-note-only sources must not change the old item's cards
    if not merge_note and set(cards) - set(getattr(it, "cards", ())):
        try:
            it = bl.transition(it.id, "cards", ",".join([*it.cards, *cards]))
            uid = getattr(bl, "last_uid", "")
        except B.BacklogError:
            pass
    return Filed(it, False, found.why, entry, uid=uid)


def file(bl, title: str, *, kind: str = "feature", priority: str = "P1", expert: str = "gideon-dev", acceptance=(),
         notes: str = "", auto: bool = False, topic: str = "", source: str = "", exclude=(), feature: str = "",
         cards=(), depends_on=(), merge_note: str = "", newer_wins: bool = False) -> Filed:
    """File after deduping. topic = root message id of the source topic (om_…); source = the caller's unique source tag (gap id / correction id…);
    exclude = item ids not to merge into (ones just created in the same batch, confirmed distinct); merge_note = on a hit append only this line, not the content;
    newer_wins = a version a person just confirmed; say it prevails when merging into an old item."""
    title = (title or "").strip()[:150]
    if not title:
        raise B.BacklogError("title is empty")
    if kind not in B.KINDS or priority not in B.PRIORITIES:    # a hit on an old item skips add: arguments must still be rejected
        raise B.BacklogError(f"unknown kind / priority: {kind!r} / {priority!r} (kind {B.KINDS}, priority {B.PRIORITIES})")
    acceptance = list(acceptance)
    B.validate(B.Item(id="bl-00000000", title=title, kind=kind, priority=priority, expert=expert, cards=list(cards),
                      depends_on=list(depends_on), acceptance=acceptance, notes=notes, auto=auto))   # validated even when reusing
    topic = topic if DD.TOPIC_RE.fullmatch(topic or "") else ""
    with _lock():
        items = bl.items()
        skip = set(exclude) | isolated(items, text=" ".join([title, notes, *acceptance]), auto=auto, depends_on=depends_on)
        found = DD.find(items, title=title, notes=notes, acceptance=acceptance, kind=kind, topic=topic,
                        source=source, exclude=skip, expert=expert)
        if found.item is not None:
            got = _merge(bl, found, title=title, priority=priority, acceptance=acceptance, notes=notes, auto=auto,
                         topic=topic, source=source, merge_note=merge_note, newer_wins=newer_wins, cards=cards)
            if got is not None:
                return got
        for tag, key in ((source, source), (f"topic {topic}", topic)):     # record the source so the same topic / source is recognized next time
            if key and key not in notes:
                notes = f"{notes}\n{tag}" if notes else tag
        it = bl.add(title, kind=kind, priority=priority, expert=expert, feature=feature, cards=cards,
                    depends_on=depends_on, acceptance=acceptance, notes=notes, auto=auto)
        return Filed(it, True, related=found.related, uid=getattr(bl, "last_uid", ""))
