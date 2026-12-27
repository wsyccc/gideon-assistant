# -*- coding: utf-8 -*-
"""Feishu adapter: event → envelope, batch → merged event, reply bookkeeping, old path when it cannot start. The store is an in-memory fake, no PG."""
from __future__ import annotations

import pytest

from feishu_bot import listener as L
from feishu_bot import queued as Q
from gideon.msgq.envelope import NORMAL, URGENT, Cfg
from gideon.msgq.pool import Batch
from gideon.msgq.spool import Spool
from gideon.msgq.store import Unreachable


class FakeFs:
    def __init__(self):
        self.replies: list = []

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.replies.append((mid, text, key))
        return {"message_id": "om_r"}

    def chat_mode(self, cid):
        return "p2p"


class FakeStore:
    def __init__(self):
        self.sent: list = []

    def mark_send(self, ids, owner, attempt):
        self.sent.append(ids)
        return True



def ev(mid, text, **kw):
    return {"message_id": mid, "text": text, "chat_type": "p2p", "sender": "ou_w", "msg_type": "text",
            "images": [], "files": [], "root_id": "", "thread_id": "", "recv_ts": 10.0, **kw}


def mk(tmp_path, process=None, marked=None):
    fs, store = FakeFs(), FakeStore()
    q = Q.FeishuQueue("elsa", fs, store, Spool(tmp_path), Cfg(bots=("elsa",)), process=process or (lambda *a: "ok"),
                      make_executor=lambda: object(), alert=lambda *a: None,
                      mark_seen=(marked if marked is not None else []).append)
    return q, fs, store


def batch(q, *events, solo=False, **row):
    rows = []
    for i, e in enumerate(events, 1):
        env = Q.envelope_of("elsa", L.burst_key(e), e, solo)
        rows.append({"id": i, "batch": 1, "lane": env.lane, "sender": env.sender, "person": env.person, "private": True,
                     "priority": env.priority, "solo": solo, "attempts": 1, "sends": 0, "envelope": env.doc(),
                     "source_msg_id": env.source_msg_id, **row})
    return Batch(rows)


def test_envelope_lane_sender_priority():
    # Red if: the session key is not the thread, group senders are batched together, confirm words do not jump the queue
    e = ev("m2", "做", root_id="m1", chat_type="group", sender="ou_t")
    env = Q.envelope_of("elsa", L.burst_key(e), e, True)
    assert (env.lane, env.sender, env.priority, env.channel, env.private) == ("m1", "m1|ou_t", URGENT, "feishu:elsa", False)
    plain = ev("m9", "几点了")
    env = Q.envelope_of("elsa", L.burst_key(plain), plain, False)
    assert (env.lane, env.priority, env.payload["message_id"]) == ("m9", NORMAL, "m9")


def test_batch_becomes_merged_event_and_replies_are_counted(tmp_path):
    # Red if: batching loses message ids / images; replies are not recorded (answered twice after a crash); process gets no per-thread executor
    got: dict = {}

    def process(e, fs, ex):
        got.update(ev=e, ex=ex, is_fake=isinstance(fs, FakeFs), seal=e["seal"](), preview=e["seal_preview"](""))
        fs.reply_text("m2", "好", key="k")
        return "replied"
    q, fs, store = mk(tmp_path, process)
    assert q._handle(batch(q, ev("m1", "a", root_id="r"), ev("m2", "b", root_id="r"))) == "replied"
    assert got["ev"]["merged_ids"] == ["m1", "m2"] and got["is_fake"] and got["seal"] and got["preview"]
    assert got["ex"] is q.executor() and not got["ev"]["cancelled"]()
    assert store.sent == [[1, 2]] and fs.replies == [("m2", "好", "k")]


def test_replayed_batch_says_so_to_the_bot(tmp_path):
    # Red if: words sent before a restart carry no replay marker, so resale's 「发吧」 publishes without a new confirmation
    q, _, _ = mk(tmp_path)
    old = batch(q, ev("m1", "发吧"))
    assert "replayed" not in q.event_of(old)
    old.replayed = True
    assert q.event_of(old)["replayed"] is True


def test_solo_batch_has_no_seal_and_cancel_flag_follows_batch(tmp_path):
    q, _, _ = mk(tmp_path)
    b = batch(q, ev("m1", "做"), solo=True)
    merged = q.event_of(b)
    assert "seal" not in merged and merged["text"] == "做"
    b.cancel.set()
    assert merged["cancelled"]()


def test_interrupted_and_give_up_say_once_and_mark_seen(tmp_path):
    # Red if: silence after an interruption (Alex waits forever), or not marked read (redelivered and done again)
    seen: list = []
    q, fs, _ = mk(tmp_path, marked=seen)
    b = batch(q, ev("m1", "a"), ev("m2", "b"))
    q._interrupted(b)
    q._give_up(b)
    assert fs.replies == [("m2", Q.INTERRUPTED, "m2:interrupted"), ("m2", Q.GAVE_UP, "m2:gave-up")]
    assert seen == ["m1", "m2", "m1", "m2"]


def test_open_queue_falls_back_to_single_thread(tmp_path, capsys):
    # Red if: a bot not listed in config uses the queue; a missing table / broken connector stops the bot from starting
    args = {"process": None, "make_executor": None, "mark_seen": None}
    assert Q.open_queue("system", FakeFs(), tmp_path, cfg=Cfg(bots=("elsa",)), **args) is None

    def boom():
        raise RuntimeError("bad conf")
    assert Q.open_queue("elsa", FakeFs(), tmp_path, cfg=Cfg(bots=("elsa",)), connect=boom, **args) is None
    assert "single-threaded" in capsys.readouterr().out


def test_open_queue_starts_even_when_db_is_down(tmp_path):
    # Red if: a machine that used the queue falls back to single thread when the DB is unreachable at start (buffering lost); or one never confirmed to have the table forces the queue (messages go in, never out)
    def down():
        raise Unreachable("down")
    args = {"cfg": Cfg(bots=("elsa",)), "connect": down, "process": None, "make_executor": None, "mark_seen": None}
    assert Q.open_queue("elsa", FakeFs(), tmp_path, **args) is None
    (tmp_path / "msgq" / "elsa").mkdir(parents=True)
    (tmp_path / "msgq" / "elsa" / "ready").touch()
    q = Q.open_queue("elsa", FakeFs(), tmp_path, cfg=Cfg(bots=("elsa",)), connect=down, process=None,
                     make_executor=None, mark_seen=None)
    try:
        assert q is not None
        q.start()
        q.add("m1", ev("m1", "hi"))
        assert q.busy("m1") and Spool(tmp_path / "msgq" / "elsa").pending()
    finally:
        q.pool.stop()


def test_failed_spool_leaves_the_inflight_mark(tmp_path):
    # Red if: persisting fails and no in-flight marker remains = the message is gone (the old marker was deleted on replay)
    q, _, _ = mk(tmp_path)

    def full(env):
        raise OSError("disk full")
    q.pool.enqueue = full
    marked: list = []
    with pytest.raises(OSError):
        q.add("m1", ev("m1", "hi"), pre=lambda: marked.append(1))
    assert marked == [1]


def test_listener_starts_queue_after_recovery_job():
    # Red if: messages are claimed before startup recovery is scheduled (recovery runs alongside new messages)
    import inspect
    src = inspect.getsource(L.run_bot)
    assert 0 < src.index("submit_job(recover, exclusive=True)") < src.index("mq.start()")


def test_alert_category_is_registered():
    from gideon import notifycat
    assert Q.ALERT_CATEGORY in notifycat.load().categories
