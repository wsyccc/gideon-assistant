# -*- coding: utf-8 -*-
"""In-flight messages lost on restart: inflight markers record the pid; dead pids do not count as busy, and are refetched by message_id and replayed on startup; restarts wait until idle."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feishu_bot import bot as B, listener as L  # noqa: E402
from gideon.dev import deploy as D  # noqa: E402


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _plant(tmp_path, pid, key, bot="system"):
    d = tmp_path / "feishu-bot"
    d.mkdir(exist_ok=True)
    f = d / f"{pid}-{key}"
    f.write_text(json.dumps({"ts": time.time(), "pid": pid, "key": key, "bot": bot}))
    return f


def test_dead_pid_mark_not_busy(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    _plant(tmp_path, _dead_pid(), "om_1")
    assert D.busy("feishu-bot") is False


def test_live_pid_mark_busy_and_written_with_pid(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    f = D.mark_inflight("feishu-bot", "om_2", bot="elsa")
    assert json.loads(f.read_text())["pid"] > 0
    assert D.busy("feishu-bot") is True
    f.unlink()
    assert D.busy("feishu-bot") is False


class _FS:
    """Real API message items have no chat_type (observed None); fill it from the chat_mode of the chat_id's group info."""
    def __init__(self, mode="p2p", chat_type=None):
        self.mode, self.chat_type, self.asked = mode, chat_type, []

    def get_message_raw(self, mid):
        return ({"message_id": "om_9", "msg_type": "text", "chat_type": self.chat_type, "chat_id": "oc_1",
                 "sender": {"id": "ou_w", "sender_type": "user"},
                 "body": {"content": json.dumps({"text": "继续修"})}, "thread_id": "omt_1", "mentions": None})

    def chat_mode(self, chat_id):
        self.asked.append(chat_id)
        if isinstance(self.mode, Exception):
            raise self.mode
        return self.mode


def test_replay_resubmits_orphan_once_for_own_bot(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    dead = _dead_pid()
    mine = _plant(tmp_path, dead, "om_9", "system")
    other = _plant(tmp_path, dead, "om_8", "elsa")
    got = []
    assert L.replay_orphans("system", _FS(), got.append) == 1
    assert [e["message_id"] for e in got] == ["om_9"] and got[0]["text"] == "继续修" and got[0]["thread_id"] == "omt_1"
    assert got[0]["replayed"] is True  # Replays are handled one by one; an earlier compound publish must not count as live authorization.
    assert not mine.exists() and other.exists()
    assert L.replay_orphans("system", _FS(), got.append) == 0      # Marker cleared, no second replay


def test_replay_skips_bot_own_message(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    _plant(tmp_path, _dead_pid(), "om_9")
    fs = _FS()
    fs.get_message_raw = lambda mid: {"message_id": "om_9", "msg_type": "text", "sender": {"sender_type": "app"}, "body": {}}
    got = []
    assert L.replay_orphans("system", fs, got.append) == 0 and got == []


def test_restart_when_idle_waits_then_gives_up(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    D.mark_inflight("feishu-bot", "om_3")
    slept = []
    out = D.restart_when_idle("feishu-bot", 10, sleep=slept.append, poll_s=5)
    assert out and out[0].startswith("⚠") and "still processing messages" in out[0] and len(slept) == 2


# ---- Replayed messages get chat_type filled from the chat_id's chat_mode ----


def _replay(tmp_path, monkeypatch, fs, bot="elsa"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    mark = _plant(tmp_path, _dead_pid(), "om_9", bot)
    got = []
    n = L.replay_orphans(bot, fs, got.append)
    return n, got, mark


def test_replay_p2p_fills_chat_type_and_not_ignored(tmp_path, monkeypatch):
    # Red if: chat_mode is not looked up by chat_id (empty chat_type -> group_ignored returns True, DM orphans are dropped, replay has no effect)
    fs = _FS("p2p")
    n, got, mark = _replay(tmp_path, monkeypatch, fs)
    assert n == 1 and got[0]["chat_type"] == "p2p" and fs.asked == ["oc_1"] and not mark.exists()
    assert B.group_ignored(got[0], fs, "elsa", live=False) is False


def test_replay_group_and_topic_map_to_group(tmp_path, monkeypatch):
    # Red if: topic groups with chat_mode=topic are not mapped to group (live events in topic groups have chat_type group) / group messages without @ are dropped
    for mode in ("group", "topic"):
        fs = _FS(mode)
        n, got, _ = _replay(tmp_path / mode, monkeypatch, fs)
        assert n == 1 and got[0]["chat_type"] == "group"
        assert B.group_ignored(got[0], fs, "elsa", live=False) is False


def test_replay_keeps_existing_chat_type_without_lookup(tmp_path, monkeypatch):
    # Red if: an item that already has chat_type is looked up anyway / overwritten by chat_mode
    fs = _FS(RuntimeError("should not query"), chat_type="p2p")
    n, got, _ = _replay(tmp_path, monkeypatch, fs)
    assert n == 1 and got[0]["chat_type"] == "p2p" and fs.asked == []


def test_replay_unknown_mode_not_submitted_and_mark_cleared(tmp_path, monkeypatch):
    # Red if: unknown / empty chat_mode is guessed as DM and replayed (a wrong guess bypasses the group "only @-ing others -> ignore" rule), or the marker is not cleared (retried on every startup)
    for i, mode in enumerate(("weird", "")):
        n, got, mark = _replay(tmp_path / str(i), monkeypatch, _FS(mode))
        assert n == 0 and got == [] and not mark.exists()


def test_replay_transient_failure_keeps_fresh_mark_then_retries(tmp_path, monkeypatch):
    # Red if: the marker is deleted on a chat-type lookup / refetch timeout (message lost forever), or old markers (past REPLAY_RETRY_S) stay and are retried forever
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    mark = _plant(tmp_path, _dead_pid(), "om_9", "elsa")
    ts = json.loads(mark.read_text())["ts"]
    got = []
    fs = _FS(RuntimeError("timeout"))
    assert L.replay_orphans("elsa", fs, got.append, now=lambda: ts + 60) == 0 and got == [] and mark.exists()
    fs2 = _FS("p2p")
    fs2.get_message_raw = lambda mid: (_ for _ in ()).throw(RuntimeError("timeout"))
    assert L.replay_orphans("elsa", fs2, got.append, now=lambda: ts + 60) == 0 and mark.exists()
    assert L.replay_orphans("elsa", _FS("p2p"), got.append, now=lambda: ts + 120) == 1 and got[0]["chat_type"] == "p2p"
    assert not mark.exists()
    stale = _plant(tmp_path, _dead_pid(), "om_7", "elsa")
    old = json.loads(stale.read_text())["ts"]
    assert L.replay_orphans("elsa", fs, got.append, now=lambda: old + L.REPLAY_RETRY_S + 1) == 0 and not stale.exists()


def test_replay_no_chat_id_not_submitted(tmp_path, monkeypatch):
    # Red if: replayed without a chat_id (empty chat_type, always dropped downstream, plus a misleading "replay" log line)
    fs = _FS("p2p")
    raw = fs.get_message_raw
    fs.get_message_raw = lambda mid: {**raw(mid), "chat_id": ""}
    n, got, _ = _replay(tmp_path, monkeypatch, fs)
    assert n == 0 and got == [] and fs.asked == []


def test_client_chat_mode_reads_chat_mode_not_chat_type():
    # Red if: the connector reads chat_type from group info (that is private / public visibility) as DM / group
    from gideon.connectors import feishu as F
    log = []

    def http(method, url, headers, body, timeout=20):
        log.append((method, url))
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 7200}
        return {"code": 0, "data": {"chat_mode": "group", "chat_type": "private"}}
    assert F.Feishu(secret_fn=lambda: "s", http=http, now=lambda: 0).chat_mode("oc_x") == "group"
    assert log[-1][0] == "GET" and log[-1][1].endswith("/im/v1/chats/oc_x")


def test_replay_chat_mode_cached_per_chat_in_one_pass(tmp_path, monkeypatch):
    # Red if: the same chat_id is queried for every message in one round (API timeouts add up per message and slow long-connection startup)
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    dead = _dead_pid()
    for k in ("om_1", "om_2", "om_3"):
        _plant(tmp_path, dead, k, "elsa")
    fs = _FS(RuntimeError("timeout"))
    assert L.replay_orphans("elsa", fs, [].append) == 0 and fs.asked == ["oc_1"]
    fs2 = _FS("group")
    got = []
    assert L.replay_orphans("elsa", fs2, got.append) == 3 and fs2.asked == ["oc_1"]


def test_retry_orphans_backs_off_until_replayed_without_restart(tmp_path, monkeypatch):
    # Red if: after a transient failure it only waits for the next restart (no in-process retry; messages stay unprocessed after recovery);
    # or it keeps sleeping / retrying with no orphan markers left
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    mark = _plant(tmp_path, _dead_pid(), "om_9", "elsa")
    fs = _FS(RuntimeError("timeout"))
    got, slept = [], []

    def sleep(d):
        slept.append(d)
        if len(slept) == 2:
            fs.mode = "p2p"         # API recovers on the second retry
    assert L.replay_orphans("elsa", fs, got.append) == 0 and mark.exists()
    assert L.retry_orphans("elsa", fs, got.append, sleep=sleep, delays=(1, 2, 3, 4)) == 1
    assert slept == [1, 2] and got[0]["chat_type"] == "p2p" and not mark.exists()
    assert L.retry_orphans("elsa", fs, got.append, sleep=slept.append) == 0 and slept == [1, 2]


def test_retry_delays_outlast_retry_window():
    # Red if: total background retry time is shorter than REPLAY_RETRY_S (the marker has not expired at the last round, so it stays until the next restart after the thread ends)
    assert sum(L.REPLAY_RETRY_DELAYS) > L.REPLAY_RETRY_S


def test_run_bot_starts_retry_thread_after_first_pass():
    # Red if: run_bot does not start the background retry thread (retry_orphans written but never called; transiently failed orphans wait for a restart)
    src = Path(L.__file__).read_text()
    first = src.index("replay_orphans(bot_id, fs, lambda ev: enqueue(ev, replay=True))")
    assert src.index("threading.Thread(target=retry_orphans", first) < src.index("cli.start()")
