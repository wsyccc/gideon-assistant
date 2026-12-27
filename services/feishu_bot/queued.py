# -*- coding: utf-8 -*-
"""Feishu inbound / outbound adapter (manual: docs/design/msg-queue.md): event -> envelope into the queue; a batch -> a merged event handed to
`bot.handle_event`; replies go back to the original thread through the original Feishu client. Gives the listener the same add / when_idle / busy as `burst.Burst`.
"""
from __future__ import annotations

import threading
import time

from gideon.msgq.envelope import NORMAL, URGENT, Cfg, Envelope, load_cfg
from gideon.msgq.pool import Batch, Handlers, Pool
from gideon.msgq.spool import Spool

from feishu_bot.burst import merge_events

INTERRUPTED = "刚才处理这条的时候服务中断了,回复可能没发全(也可能没发出来),事情也不保证做完;要我重做就再说一次。"
GAVE_UP = "这条试了几次都没处理成,先放下了;要的话再说一次。"
EXPIRED = "这条排了太久还没处理完,先放下了;要的话再说一次。"
DAMAGED = "这条的原文在本机没保住,没有处理;请再说一次。"
SPOOLED = "消息收到了,但记录库暂时连不上,恢复后接着处理。"
ALERT_CATEGORY = "msgq.backlog"


def channel_of(bot_id: str) -> str:
    return f"feishu:{bot_id}"


def envelope_of(bot_id: str, key: str, ev: dict, solo: bool) -> Envelope:
    """key = listener.burst_key ("thread|speaker" in group chats)."""
    from feishu_bot.bot import is_cancel, is_confirm, thread_key
    text = ev.get("text") or ""
    urgent = bool(text) and (is_confirm(text) or is_cancel(text))
    return Envelope(
        source="feishu", channel=channel_of(bot_id), source_msg_id=ev["message_id"], lane=thread_key(ev), sender=key,
        person=ev.get("sender") or "", text=text, attachments=[*(ev.get("images") or ()), *(ev.get("files") or ())],
        reply={k: ev.get(k) or "" for k in ("message_id", "chat_id", "chat_type", "thread_id", "root_id")},
        priority=URGENT if urgent else NORMAL, solo=solo, private=ev.get("chat_type") == "p2p",
        received=float(ev.get("recv_ts") or time.time()),
        payload={k: v for k, v in ev.items() if not callable(v)})


class SendTracker:
    """Wraps the Feishu client: record before sending a reply / message (not redone on reclaim). Once recorded it stays (a long reply may only have its tail rejected).
    Everything else passes through and isinstance still works. on_send raising = ⛔ do not send this one."""

    def __init__(self, fs, on_send):
        self._fs, self._on_send = fs, on_send

    @property
    def __class__(self):
        return type(self._fs)

    def __getattr__(self, name):
        value = getattr(self._fs, name)
        if not (callable(value) and name.startswith(("reply_", "send_"))):
            return value

        def send(*args, **kwargs):
            self._on_send()
            return value(*args, **kwargs)
        return send


class FeishuQueue:
    def __init__(self, bot_id: str, fs, store, spool: Spool, cfg: Cfg, *, process, make_executor, alert, mark_seen):
        """process(ev, fs, executor) -> label (given by the listener: writes the inflight marker + handle_event); make_executor() once per thread."""
        self.bot_id, self.fs, self.process, self.make_executor, self.mark_seen = bot_id, fs, process, make_executor, mark_seen
        self._local = threading.local()
        self.pool = Pool(store, channel_of(bot_id), cfg,
                         Handlers(handle=self._handle, interrupted=self._interrupted, give_up=self._give_up,
                                  notice=self._notice, alert=alert, expired=self._expired, damaged=self._damaged),
                         spool)

    connect = None

    def start(self) -> None:
        self.pool.start(self.connect)

    # ---- interface used by the listener (same as Burst) ----

    def add(self, key: str, ev: dict, *, solo: bool = False, pre=None) -> None:
        """pre (the on-disk marker while batching) is normally unused: an envelope written to local disk is already durable."""
        try:
            status = self.pool.enqueue(envelope_of(self.bot_id, key, ev, solo))
        except Exception:
            if pre:
                pre()            # cannot persist: at least leave the in-flight marker so a restart re-pulls and replays
            raise
        if status != "queued":          # redelivery: already received
            print(f"feishu-bot[{self.bot_id}]: {ev.get('message_id')} → {status}", flush=True)

    def when_idle(self, thread, fn):
        return self.pool.when_idle(thread, fn)

    def busy(self, thread=None) -> bool:
        return self.pool.busy(thread)

    # ---- queue callbacks ----

    def executor(self):
        if not hasattr(self._local, "ex"):
            self._local.ex = self.make_executor()
        return self._local.ex

    def event_of(self, batch: Batch) -> dict:
        merged = merge_events([dict(e.payload) for e in batch.envelopes])
        merged["cancelled"] = batch.cancel.is_set
        if not batch.solo:
            merged["seal"] = lambda: self.pool.seal(batch)
        merged["seal_preview"] = lambda preview: self.pool.seal(batch, preview or "")
        if batch.replayed:                      # received before a restart / attempted once and unfinished: actions needing a decision must be re-confirmed
            merged["replayed"] = True
        merged["busy"] = self.pool.busy
        return merged

    def _handle(self, batch: Batch) -> str:
        ev = self.event_of(batch)
        fs = SendTracker(self.fs, lambda: self.pool.sent(batch))
        tag = self.process(ev, fs, self.executor())
        print(f"feishu-bot[{self.bot_id}]: {ev['message_id']} → {tag}", flush=True)
        return tag

    def _say(self, mid: str, text: str, kind: str) -> None:
        self.fs.reply_text(mid, text, key=f"{mid}:{kind}", in_thread=True)

    def _close_out(self, batch: Batch, text: str, kind: str) -> None:
        envs = batch.envelopes
        self._say(envs[-1].source_msg_id, text, kind)
        for env in envs:
            self.mark_seen(env.source_msg_id)

    def _expired(self, batch: Batch) -> None:
        in_background(self._close_out, batch, EXPIRED, "expired")

    def _interrupted(self, batch: Batch) -> None:
        self._close_out(batch, INTERRUPTED, "interrupted")

    def _give_up(self, batch: Batch) -> None:
        in_background(self._close_out, batch, GAVE_UP, "gave-up")      # the scheduler thread gets here too, ⛔ no waiting on the network

    def _damaged(self, batch: Batch) -> None:
        self._close_out(batch, DAMAGED, "damaged")

    def _notice(self, env: Envelope) -> None:
        in_background(self._say, env.source_msg_id, SPOOLED, "spooled")


def in_background(fn, *args) -> None:
    """Alerts / spool notices fire under the scheduler lock: sending uses the network, so on another thread (⛔ never block intake)."""
    def run():
        try:
            fn(*args)
        except Exception as e:
            print(f"feishu-bot: queue notice send failed {type(e).__name__}", flush=True)
    threading.Thread(target=run, daemon=True, name="msgq-say").start()


def push_alert(title: str, body: str, key: str) -> None:
    from gideon import notifyclient
    in_background(notifyclient.push, title, body, ALERT_CATEGORY, key)


def open_queue(bot_id: str, fs, state_base, *, process, make_executor, mark_seen, cfg: Cfg | None = None,
               connect=None) -> FeishuQueue | None:
    """Should this bot use the queue -> the queue (not started; the caller arranges startup recovery, then calls `start()`); should not / cannot start (table missing, driver missing, DB unreachable) -> None (old single thread).
    If the table was confirmed before and it is only unreachable now -> still use the queue (messages spool locally, redelivered after recovery)."""
    from gideon.msgq import store as ST
    try:
        cfg = cfg or load_cfg()
        if bot_id not in cfg.bots:
            return None
        if connect is None:
            connect, schema = ST.connector()
        else:
            schema = "gideon"
        store = ST.PgStore(connect, schema)
        folder = state_base / "msgq" / bot_id
        seen_table = folder / "ready"
        try:
            if not store.ready():
                print(f"feishu-bot[{bot_id}]: ⚠ queue table missing (migration 0035 not run), staying single-threaded", flush=True)
                return None
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            seen_table.touch()
        except ST.Unreachable as e:
            if not seen_table.exists():
                print(f"feishu-bot[{bot_id}]: ⚠ {e}, queue table never confirmed, staying single-threaded", flush=True)
                return None
            print(f"feishu-bot[{bot_id}]: ⚠ {e}; spooling messages locally first", flush=True)
        q = FeishuQueue(bot_id, fs, store, Spool(folder), cfg, process=process,
                        make_executor=make_executor, alert=push_alert, mark_seen=mark_seen)
        q.connect = connect
        return q
    except Exception as e:  # a queue that fails to start ⛔ must not silence the bot
        print(f"feishu-bot[{bot_id}]: ⚠ queue failed to start {type(e).__name__}: {str(e)[:200]}, staying single-threaded", flush=True)
        return None
