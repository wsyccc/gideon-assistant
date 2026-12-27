# -*- coding: utf-8 -*-
"""Feishu long-connection listener: resident on the server (pm2 feishu-bot), dials out to Feishu's websocket, so no public ingress is needed.

On im.message.receive_v1 -> hand off to a thread pool immediately (Feishu wants an ack within 3 s; a model turn takes seconds to tens of seconds) -> `bot.handle_event`.
The App Secret lives only in memory: `secretstore` fetches it for the lark SDK and the `Feishu` client; never written to disk or logs.
The SDK ws connection reconnects on its own; if the process dies pm2 restarts it.
"""
from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services"))


def event_to_dict(data) -> dict:
    """SDK P2ImMessageReceiveV1 -> the flat dict bot.handle_event expects."""
    m, s = data.event.message, data.event.sender
    return {"message_id": m.message_id, "chat_type": m.chat_type, "chat_id": getattr(m, "chat_id", "") or "", "msg_type": m.message_type,
            "text": _text(m.message_type, m.content), "images": _images(m.message_type, m.content, m.message_id),
            "files": _files(m.message_type, m.content, m.message_id),
            "thread_id": getattr(m, "thread_id", "") or "",
            "root_id": getattr(m, "root_id", "") or "", "parent_id": getattr(m, "parent_id", "") or "", "sender": (s.sender_id.open_id if s and s.sender_id else ""),
            "union_id": (getattr(s.sender_id, "union_id", "") or "") if s and s.sender_id else "",
            "sender_type": (getattr(s, "sender_type", "") or "") if s else "", "mention_ids": _sdk_mention_ids(m),
            # Receive time: a confirm with no reply target only accepts versions delivered before this; on Feishu delivery delays use its recorded send time
            "recv_ts": recv_time(getattr(m, "create_time", None), time.time())}


def recv_time(create_time, received: float) -> float:
    """Receive time = the earlier of local receipt (same clock bot uses for delivery) and Feishu's send time (ms): on first-delivery / replay delays,
    a "做" ("do") sent before the new version was delivered must not look like it saw the new version just because it arrived late. Falls back to local receipt if send time is missing."""
    try:
        sent = int(create_time or 0) / 1000
    except (TypeError, ValueError):
        sent = 0
    return min(received, sent) if sent > 0 else received


def _sdk_mention_ids(m) -> list[str]:
    """SDK event mentions[].id is a UserId (open_id / union_id / user_id): keep all; bot.group_ignored checks against the bot's own id."""
    out: list[str] = []
    for x in getattr(m, "mentions", None) or []:
        uid = getattr(x, "id", None)
        for k in ("open_id", "union_id", "user_id"):
            v = getattr(uid, k, "") if uid is not None else ""
            if v:
                out.append(str(v))
    return out


def self_id_refresher(fs, start=None):
    """-> kick(): if our own id is not cached, refetch once in a background thread (/bot/v3/info, with failure backoff); one at a time, never blocks the callback."""
    lock = threading.Lock()
    start = start or (lambda f: threading.Thread(target=f, daemon=True, name="self-ids").start())

    def kick() -> None:
        if fs.cached_self_ids() or not lock.acquire(blocking=False):
            return

        def run() -> None:
            try:
                fs.self_ids()
            finally:
                lock.release()
        start(run)
    return kick


def prefilter_ignored(e: dict, fs, bot_id: str, kick) -> bool:
    """Group pre-filter inside the long-connection callback (ack within 3 s, no network): with a cached id, judge by it and drop what is not ours.
    Without a cache, only pass messages whose @-mentions include the registered ELSA_OPEN_ID; never drop ones judged "only @-ing someone else" (the registered id may be stale) --
    mark them judge_live so the worker judges them individually with the live id (never batch-judged: otherwise the last message decides the whole batch);
    the id is also refetched in the background so a wrong registered id self-heals."""
    from feishu_bot import bot as B
    cached = fs.cached_self_ids()
    if e.get("mention_ids") and not cached:
        kick()
    if not B.group_ignored(e, fs, bot_id, live=False):
        return False
    if e.get("chat_type") == "group" and e.get("mention_ids") and not cached and bot_id != "system" \
            and e.get("sender_type") != "app":
        e["judge_live"] = True
        return False
    return True


def burst_key(ev: dict) -> str:
    """Buffer key: DMs by topic; groups by "topic + speaker" -- since the bot replies in groups without @, a stranger's message must never be merged into a family batch
    and handled under the last speaker's identity."""
    from feishu_bot.bot import thread_key
    k = thread_key(ev)
    return f"{k}|{ev.get('sender', '')}" if ev.get("chat_type") == "group" else k


def solo_word(ev: dict) -> bool:
    """Confirm / cancel words ("做", "取消", ... = do, cancel) must never be buffered: merged with later messages they would not be recognized. Same rule for DMs and groups."""
    from feishu_bot.bot import is_cancel, is_confirm
    t = ev.get("text") or ""
    return bool(t) and (is_confirm(t) or is_cancel(t))


# User-facing toast (Chinese by design).
CARD_WAIT_TOAST = "刚收到的消息还在处理,几秒后再点"


def claim_card(act: dict, burst, claim, put=None):
    """Confirmation cards: if this topic still has buffered / in-process messages (incl. startup replay) -> do not claim yet, reply with a toast.
    Cards are claimed on the callback thread, outside the topic barrier; clicking an old card before a just-sent edit is processed would run the old action. Judged by the card's value.key (topic),
    so other busy topics do not block; check, claim and job enqueue (put) are atomic under the Burst lock -- later same-topic messages must never be enqueued ahead of a claimed card.
    The one-click kill (mcpgw), idle cards, shared decision cards (ownerdecide), MCP confirm cards (mcpconfirm) and course decision cards (courseclash / coursechg / courseundo)
    bypass this. claim() -> (resp, job); -> (resp, job not yet enqueued)."""
    from feishu_bot import clashwire as CW
    v = act.get("value") or {}
    topics = (v.get("key"), v.get("okey")) if v.get("okey") else v.get("key") or None
    if (v.get("mcpgw") or v.get("idle") or v.get("caldiff") or v.get("ownerdecide") or v.get("mcpconfirm")
            or any(v.get(k) for k in CW.KEYS)):
        return claim()
    if v.get("mailpick") or v.get("topicask"):      # topic decision cards use the same queueing (it reads the decision store in the job)
        # queued behind unprocessed messages of this topic, but claim outside the Burst lock: it reads the decision store and a slow connection ⛔ must not block message intake
        wait = ({"toast": {"type": "info", "content": CARD_WAIT_TOAST}}, None)
        ok, _ = burst.when_idle(v.get("key") or None, lambda: None)
        if not ok:
            return wait
        resp, job = claim()
        if job is None or put is None:
            return resp, job
        # new words arrived in the topic during the DB read: let them be processed first (the job has claimed nothing, safe to drop); if idle, enqueue inside the lock, later ones queue behind
        ok, _ = burst.when_idle(v.get("key") or None, lambda: put(job))
        return (resp, None) if ok else wait
    def claim_and_put():
        resp, job = claim()
        if job is not None and put is not None and not getattr(job, "urgent", False):
            put(job)
            return resp, None
        return resp, job
    ok, out = burst.when_idle(topics, claim_and_put)
    return out if ok else ({"toast": {"type": "info", "content": CARD_WAIT_TOAST}}, None)


def _api_mention_ids(m: dict) -> list[str]:
    """API message items: mentions[].id is a string (id_type defaults to open_id)."""
    return [str(x.get("id")) for x in m.get("mentions") or [] if isinstance(x, dict) and x.get("id")]


def _post_rows(content: str) -> list:
    """Paragraphs of a rich-text (post) message: events carry {title, content: [[elements...]...]}, sometimes wrapped in a locale layer {zh_cn: {...}}."""
    try:
        d = json.loads(content or "{}")
    except ValueError:
        return []
    if isinstance(d, dict) and "content" not in d:
        d = next((v for v in d.values() if isinstance(v, dict) and "content" in v), {})
    rows = d.get("content") if isinstance(d, dict) else None
    return [r for r in rows if isinstance(r, list)] if isinstance(rows, list) else []


def _text(msg_type: str, content: str) -> str:
    import re
    if msg_type == "post":       # Mixed text+image (one-line resale: photo + words in one message): take text paragraphs only
        t = "\n".join("".join(str(e.get("text", "")) for e in row if isinstance(e, dict) and e.get("tag") in ("text", "a"))
                      for row in _post_rows(content)).strip()
        return re.sub(r"@_user_\d+\s*", "", t).strip()
    if msg_type != "text":
        return ""
    try:
        t = str(json.loads(content or "{}").get("text", ""))
    except ValueError:
        return ""
    return re.sub(r"@_user_\d+\s*", "", t).strip()


def _images(msg_type: str, content: str, message_id: str) -> list[dict]:
    """Images in a message -> [{mid, key}] (in order; download needs message id + image_key). Only image messages and img inside post."""
    keys: list[str] = []
    if msg_type == "image":
        try:
            k = json.loads(content or "{}").get("image_key", "")
        except (ValueError, AttributeError):
            k = ""
        keys = [k] if k else []
    elif msg_type == "post":
        keys = [str(e["image_key"]) for row in _post_rows(content) for e in row
                if isinstance(e, dict) and e.get("tag") == "img" and e.get("image_key")]
    return [{"mid": message_id, "key": k} for k in keys]


def _files(msg_type: str, content: str, message_id: str) -> list[dict]:
    """File message → [{mid, key, name}] (used as attachments when sending mail)."""
    if msg_type != "file":
        return []
    try:
        body = json.loads(content or "{}")
        key, name = str(body.get("file_key") or ""), str(body.get("file_name") or "")
    except (ValueError, AttributeError):
        return []
    return [{"mid": message_id, "key": key, "name": name}] if key else []


LLM_BUDGET_S = 600.0     # Wait up to 10 min for Qwen (a tool-using turn measured 34 s; the 90 s default was too tight)


CHAT_QUEUE_MAX_S = 100.0     # Chat queue cap 90-120 s (previously only the server's 10 s); on timeout fall back to Codex -> Claude (system and family topics alike)


def make_llm():
    from gideon.gateway.llm import LLMConfig, LocalLLM
    return LocalLLM(LLMConfig.load(), priority="interactive", purpose="gideon.feishu", budget_s=LLM_BUDGET_S,
                    queue_max_s=CHAT_QUEUE_MAX_S)


BOT_IDS = ("elsa", "system")


def system_state(base: Path) -> Path:
    """The system bot's own dedup / pending dirs (written separately from the elsa process so two processes never fight over one seen.json); notification context / repair records stay in base."""
    p = base / "system"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _pending_mark(key: str, bot_id: str, recv_ts: float | None = None):
    """Persist a marker as soon as a message arrives (before in-memory buffering) so replay_orphans can replay it if the process restarts during the 6 s window or while queued.
    The marker carries the original receive time, reused on replay."""
    from gideon.dev import deploy as D
    return D.mark_inflight("feishu-bot", key, bot=bot_id, **({"recv_ts": recv_ts} if recv_ts is not None else {}))


def mark_event(ev: dict, bot_id: str):
    """Rewrite the same marker before buffering and when the worker starts (pid-message id; autosync checks it before swapping code; deleted when done):
    it carries the receive time so rewrites keep it and a crash mid-processing still replays with the original receive time."""
    return _pending_mark(ev.get("message_id") or "x", bot_id, ev.get("recv_ts"))


def _clear_pending_mark(bot_id: str, key: str) -> None:
    import os
    from gideon.dev import deploy as D
    if key:
        (D._inflight_dir("feishu-bot") / f"{os.getpid()}-{key}").unlink(missing_ok=True)


REPLAY_RETRY_S = 3600.0   # On transient query failures keep orphan markers for retry, but only this long (older messages are stale to replay)
REPLAY_RETRY_DELAYS = (30, 120, 300, 900, 2400)   # Background retry intervals (s); total > REPLAY_RETRY_S so the last round always clears expired markers


def replay_orphans(bot_id: str, fs, submit_ev, *, now=None) -> int:
    """On startup, scan this bot's leftover inflight markers (dead pid): refetch each by message_id and reprocess.
    seen is recorded only after processing, so finished messages are not repeated; unfinished ones are picked up here.
    Refetch / chat-type lookup raising (timeout, rate limit) = transient: the marker is kept for retry within REPLAY_RETRY_S, cleared after that;
    ones that definitely should not be replayed (sent by the bot itself, empty refetch, DM vs group undeterminable) are cleared and logged.
    Within a round chat_mode is cached per chat_id (failures too), so API timeouts do not add up per message and slow startup. Returns messages replayed this round."""
    import time
    from gideon.dev import deploy as D
    t = (now or time.time)()
    n, cache = 0, {}
    for m in D.orphaned_marks("feishu-bot", bot=bot_id):
        if m.get("kind") == "caldiff":               # in-flight markers of mail calendar confirm cards belong to recover_caldiff; ⛔ do not refetch as a Feishu message id
            Path(m["file"]).unlink(missing_ok=True)
            continue
        mid = str(m.get("key") or "")
        item, state = None, "skip"
        try:
            if mid and mid != "x":
                item = fs.get_message_raw(mid)
        except Exception as e:  # noqa: BLE001
            print(f"feishu-bot[{bot_id}]: orphan message {mid} refetch failed {type(e).__name__}", flush=True)
            state = "retry"
        ev = item_to_event(item) if item else None
        if ev:
            state = fill_chat_type(ev, fs, bot_id, cache)
        if state == "retry" and t - float(m.get("ts") or 0) < REPLAY_RETRY_S:
            print(f"feishu-bot[{bot_id}]: orphan message {mid} transient failure, marker kept for retry", flush=True)
            continue
        Path(m["file"]).unlink(missing_ok=True)
        if state == "ok":
            print(f"feishu-bot[{bot_id}]: replaying orphan message {mid}", flush=True)
            ev["replayed"] = True
            # Original receive time (old markers without it use the marker time): never the replay time, or a "做" received before the crash would look like it arrived after the new version.
            ev["recv_ts"] = recv_time(item.get("create_time"), float(m.get("recv_ts") or m.get("ts") or 0))
            submit_ev(ev)
            n += 1
    return n


def retry_orphans(bot_id: str, fs, submit_ev, *, sleep=None, delays=REPLAY_RETRY_DELAYS) -> int:
    """Markers still left after the first round (run synchronously before the long connection starts) = transient failures: retry in the background with backoff, not only on next restart.
    Ends early when no markers remain; the last round is past REPLAY_RETRY_S, so expired markers are always cleared. Returns total messages replayed."""
    import time
    from gideon.dev import deploy as D
    sleep = sleep or time.sleep
    n = 0
    for d in delays:
        if not D.orphaned_marks("feishu-bot", bot=bot_id):
            break
        sleep(d)
        try:
            n += replay_orphans(bot_id, fs, submit_ev)
        except Exception as e:  # noqa: BLE001
            print(f"feishu-bot[{bot_id}]: orphan replay retry error {type(e).__name__}", flush=True)
    return n


_CHAT_MODE_TO_TYPE = {"p2p": "p2p", "group": "group", "topic": "group"}   # Live events in topic groups also have chat_type group


def fill_chat_type(ev: dict, fs, bot_id: str = "", cache: dict | None = None) -> str:
    """API message items have no chat_type (observed None), and without it bot.group_ignored drops everything as neither DM nor group.
    Fill it from the chat_mode of the chat_id's group info -> "ok"; no chat_id / unknown chat_mode -> "skip" (no replay, never guess DM --
    a wrong guess would bypass the group @ rules); lookup raising -> "retry" (transient; caller keeps the marker)."""
    if ev.get("chat_type") in ("p2p", "group"):
        return "ok"
    if not ev.get("chat_id"):
        print(f"feishu-bot[{bot_id}]: orphan message {ev.get('message_id')} has no chat_id; cannot tell DM from group, not replaying", flush=True)
        return "skip"
    cid = ev["chat_id"]
    cache = {} if cache is None else cache
    if cid not in cache:
        try:
            cache[cid] = fs.chat_mode(cid)
        except Exception as e:  # noqa: BLE001
            cache[cid] = e
    mode = cache[cid]
    if isinstance(mode, Exception):
        print(f"feishu-bot[{bot_id}]: orphan message {ev.get('message_id')} chat type lookup failed {type(mode).__name__}", flush=True)
        return "retry"
    ct = _CHAT_MODE_TO_TYPE.get(mode, "")
    if not ct:
        print(f"feishu-bot[{bot_id}]: orphan message {ev.get('message_id')} unknown chat_mode={mode!r}, not replaying", flush=True)
        return "skip"
    ev["chat_type"] = ct
    return "ok"


def item_to_event(m: dict) -> dict | None:
    """API message item -> the flat dict handle_event expects; messages sent by the bot itself are not replayed."""
    s = m.get("sender") or {}
    if s.get("sender_type") == "app":
        return None
    msg_type = m.get("msg_type", "")
    content = (m.get("body") or {}).get("content") or "{}"
    return {"message_id": m.get("message_id", ""), "chat_type": m.get("chat_type") or "", "chat_id": m.get("chat_id", "") or "",
            "msg_type": msg_type, "text": _text(msg_type, content), "images": _images(msg_type, content, m.get("message_id", "")),
            "files": _files(msg_type, content, m.get("message_id", "")),
            "thread_id": m.get("thread_id", "") or "",
            "root_id": m.get("root_id", "") or "", "parent_id": m.get("parent_id", "") or "",
            "sender": s.get("id", ""), "union_id": "",
            "sender_type": s.get("sender_type", "") or "", "mention_ids": _api_mention_ids(m)}


def _fresh_executor(reg):
    """For the urgent thread: build a fresh one (Store's sqlite connection is thread-bound); never run recover (that belongs to worker-pool startup)."""
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    return Executor(reg, Store())


def _make_executor(reg):
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    ex = Executor(reg, Store())
    ex.recover()
    return ex


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def card_event_to_dict(data) -> dict:
    """SDK P2CardActionTrigger -> the flat dict handle_card_action expects."""
    e = data.event
    op, ctx, a = e.operator, e.context, e.action
    return {"sender": (op.open_id if op else "") or "", "union_id": (op.union_id if op else "") or "",
            "message_id": (ctx.open_message_id if ctx else "") or "", "value": dict((a.value if a else None) or {}),
            "chat_id": (getattr(ctx, "open_chat_id", "") if ctx else "") or "",      # course-group cards accept only the registered group
            "event_id": str(getattr(getattr(data, "header", None), "event_id", "") or ""),   # Dedup repeated deliveries
            "event_ms": _int(getattr(getattr(data, "header", None), "create_time", 0))}      # Actual click time (ms)


def run_bot(bot_id: str) -> int:
    """Run one bot's long connection (blocking). The lark ws event loop is a module-level global, so two Clients cannot run in one process: one bot per process."""
    import lark_oapi as lark
    from feishu_bot import bot as B
    from feishu_bot import fixsession as FS
    importlib.import_module("feishu_bot.turnflow")      # compile the graph at process start (compiling after a code swap would read mismatched source)
    from gideon import notifycat
    from gideon.config import registry
    from gideon.connectors.feishu import APP_ID, Feishu, load_secret

    reg = registry()
    base = B.state_dir()
    if bot_id == "system":
        b = notifycat.load().bots["system"]
        app_id, secret_fn, st = b.app_id, (lambda: load_secret(b.secret_name)), system_state(base)
    else:
        app_id, secret_fn, st = APP_ID, load_secret, base
    fs = Feishu(app_id=app_id, secret_fn=secret_fn)
    # Single-thread worker pool: the SQLite connection (Store) belongs to the thread that created it, so the executor must be built and used on that thread; two people at home, serial is plenty,
    # and it avoids interleaved writes. Callback threads only enqueue events (Feishu wants an ack within 3 s).
    pool = ThreadPoolExecutor(max_workers=1)
    box: dict = {}

    def process(ev: dict, bot_fs, executor) -> str:
        """Hand a batch of events to the bot (shared by both modes): keep the inflight marker while processing (autosync waits on it before swapping code), clear after."""
        mark = None
        try:
            mark = mark_event(ev, bot_id)
        except Exception:  # Marker failure does not affect handling
            pass
        try:
            return B.handle_event(ev, fs=bot_fs, reg=reg, executor=executor, llm_factory=make_llm,
                                  state=st, bot_id=bot_id, shared=base, fixer=FS.fix if bot_id == "system" else None)
        finally:
            if mark is not None:
                mark.unlink(missing_ok=True)
            c = ev.get("cancelled")
            if not (c and c()):      # An interrupted batch is folded into the new one, which inherits the markers; each merged message is cleared only after processing
                for m in ev.get("merged_ids") or [ev.get("message_id", "")]:
                    _clear_pending_mark(bot_id, m)

    def get_ex():                # only called on the worker thread; in single-thread mode the Store belongs to it
        if "ex" not in box:
            box["ex"] = _make_executor(reg)
        return box["ex"]

    def work(ev: dict) -> None:
        try:
            print(f"feishu-bot[{bot_id}]: {ev['message_id']} → {process(ev, fs, get_ex())}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"feishu-bot[{bot_id}]: {ev.get('message_id')} handling error {type(e).__name__}", flush=True)

    def submit(key: str, merged: dict) -> None:
        def run():
            try:
                work(merged)
            finally:
                burst.done(key, merged)      # Every batch pairs with exactly one done so the busy count never leaks (card confirmation relies on it)
        pool.submit(run)

    from feishu_bot.burst import Burst
    from feishu_bot.bot import mark_seen, thread_key
    from feishu_bot.queued import open_queue
    # Message queue (only for bots listed in config/msgq.toml): different topics run in parallel, each worker builds its own executor
    mq = open_queue(bot_id, fs, base, process=process, make_executor=lambda: _fresh_executor(reg),
                    mark_seen=lambda m: mark_seen(st, m))
    burst = mq or Burst(submit)

    def submit_job(job, lanes=(), *, exclusive: bool = False) -> None:
        """Execution after a card claim / startup recovery: queue mode orders by conversation key, confirms are urgent; single-thread mode submits to the pool as is."""
        if mq:
            mq.pool.submit_job(job, lanes, exclusive=exclusive)
        else:
            pool.submit(job)

    def job_executor():
        return mq.executor() if mq else get_ex()

    def enqueue(e: dict, replay: bool = False) -> None:
        """One entry for received messages and replayed orphans: under the Burst lock, persist the marker first, then buffer --
        marking and buffering are atomic w.r.t. card claims; replayed old markers were deleted, so they are rebuilt here and a restart during the window can replay again.
        In queue mode an envelope in the DB is already durable; one message id is processed once."""
        def mark() -> None:
            try:
                mark_event(e, bot_id)      # Persist first, then enqueue
            except Exception as ex:  # noqa: BLE001
                print(f"feishu-bot[{bot_id}]: failed to persist marker {type(ex).__name__}", flush=True)
        # Merge into one request after 6 s of quiet; confirm / cancel words are not buffered and run alone immediately
        # Replayed orphans are handled one by one (never batched: if the last one had been marked seen before the crash, the whole batch would be judged a duplicate and the earlier ones lost)
        burst.add(burst_key(e), e, solo=replay or bool(e.get("judge_live")) or solo_word(e), pre=mark)

    kick = self_id_refresher(fs)
    kick()      # Warm up the bot's own id

    def on_message(data) -> None:
        e = event_to_dict(data)
        if prefilter_ignored(e, fs, bot_id, kick):      # Group messages not for this bot never enter the buffer, so they cannot merge into other messages
            print(f"feishu-bot[{bot_id}]: {e.get('message_id')} → ignored-group", flush=True)
            return
        enqueue(e)

    def on_card(data):
        """card.action.trigger: ack within 3 s; the real execution on confirm goes to the worker pool."""
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        act = card_event_to_dict(data)
        v = act.get("value") or {}
        lanes = tuple(x for x in (v.get("key"), v.get("okey")) if isinstance(x, str))
        try:
            resp, job = claim_card(act, burst, lambda: B.handle_card_action(
                act, fs=fs, reg=reg, executor=job_executor, state=st, bot_id=bot_id,
                fresh_executor=lambda: _fresh_executor(reg), fixer=FS.fix if bot_id == "system" else None),
                lambda j: submit_job(j, lanes))
        except Exception as e:  # noqa: BLE001
            print(f"feishu-bot[{bot_id}]: card callback error {type(e).__name__}", flush=True)
            # User-facing toast (Chinese by design).
            resp, job = {"toast": {"type": "error", "content": "处理失败,请稍后再点一次"}}, None
        if job is not None and getattr(job, "urgent", False):   # Public-ingress one-click kill: no queueing
            try:
                threading.Thread(target=job, daemon=True, name="mcpgw-kill").start()
            except RuntimeError:     # Thread failed to start (resources exhausted): fall back to the worker pool; slower, but it must still shut off
                submit_job(job)
        elif job is not None:
            submit_job(job, lanes)
        return P2CardActionTriggerResponse(resp)

    try:
        from feishu_bot.bot import recover_executions

        def recover():       # Runs on the worker thread (executor / Store belong to it); messages are processed only after it
            if mq:
                try:
                    _make_executor(reg)      # collect receipts left by a crash once at startup (per-worker executors no longer do)
                except Exception as e:
                    print(f"feishu-bot[{bot_id}]: crash-receipt collection error {type(e).__name__}", flush=True)
            try:
                k = recover_executions(st, fs=fs, reg=reg, executor=job_executor)
                if k:
                    print(f"feishu-bot[{bot_id}]: resumed {k} confirmed execution(s)", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"feishu-bot[{bot_id}]: recovery error {type(e).__name__}", flush=True)
            try:
                k2 = B.recover_caldiff(st, fs=fs, reg=reg, executor=job_executor, bot_id=bot_id)
                if k2:
                    print(f"feishu-bot[{bot_id}]: resumed {k2} mail calendar confirm(s)", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"feishu-bot[{bot_id}]: mail calendar confirm recovery error {type(e).__name__}", flush=True)
        submit_job(recover, exclusive=True)
    except Exception as e:  # noqa: BLE001
        print(f"feishu-bot[{bot_id}]: recovery error {type(e).__name__}", flush=True)
    if mq:
        mq.start()          # startup recovery is queued first; only then start claiming
    def recover_kills():         # Public-ingress one-click kill: re-close those with no recorded result after the last ack (skip if resumed after the click)
        try:
            k = B.recover_mcpgw_kills(st, fs=fs, reg=reg, executor=lambda: _fresh_executor(reg), bot_id=bot_id)
            if k:
                print(f"feishu-bot[{bot_id}]: finished {k} interrupted one-click kill(s)", flush=True)
        except Exception as e:
            print(f"feishu-bot[{bot_id}]: one-click kill recovery error {type(e).__name__}", flush=True)
    # Runs in the background: a single Feishu request can be slow (default timeout 20 s); never hold up long-connection startup. It cannot overwrite result cards of new clicks (killswitch._CARD_TS)
    threading.Thread(target=recover_kills, daemon=True, name="mcpgw-kill-recover").start()
    try:
        # Replay also goes through Burst (never straight into the pool), so card confirmation can see this topic still has unprocessed orphan edits
        replay_orphans(bot_id, fs, lambda ev: enqueue(ev, replay=True))
    except Exception as e:  # noqa: BLE001
        print(f"feishu-bot[{bot_id}]: orphan replay error {type(e).__name__}", flush=True)
    # Markers left by transient failures (timeout / rate limit): retry in the background with backoff; never hold up long-connection startup
    threading.Thread(target=retry_orphans, args=(bot_id, fs, lambda ev: enqueue(ev, replay=True)),
                     daemon=True, name="feishu-replay-retry").start()

    handler = (lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message)
               .register_p2_card_action_trigger(on_card).build())
    cli = lark.ws.Client(app_id, secret_fn(), event_handler=handler, domain=lark.LARK_DOMAIN, log_level=lark.LogLevel.INFO)
    print(f"feishu-bot[{bot_id}]: long connection starting app={app_id}", flush=True)
    cli.start()
    return 0


def supervise(bot_id: str, *, popen=None, sleep=None, rounds: int | None = None) -> None:
    """Run another bot in a child process; when it exits, wait a few seconds and restart it (pm2 only sees the main process). rounds is for tests only."""
    import subprocess
    import time
    popen, sleep = popen or subprocess.Popen, sleep or time.sleep
    n = 0
    while rounds is None or n < rounds:
        n += 1
        p = popen([sys.executable, str(Path(__file__).resolve()), "--bot", bot_id])
        p.wait()
        print(f"feishu-bot: {bot_id} child process exited rc={p.returncode}, restarting in 3 s", flush=True)
        sleep(3)


def main(argv=None) -> int:
    import argparse
    import threading
    ap = argparse.ArgumentParser()
    ap.add_argument("--bot", choices=BOT_IDS, default="")
    a = ap.parse_args(argv)
    if a.bot:                                   # Child process: run only this one bot
        return run_bot(a.bot)
    # No args (pm2 entry): this process serves elsa and spawns the system child process -- one pm2 entry serves both apps
    threading.Thread(target=supervise, args=("system",), daemon=True).start()
    return run_bot("elsa")


if __name__ == "__main__":
    sys.exit(main())
