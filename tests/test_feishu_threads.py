# -*- coding: utf-8 -*-
"""feishu.recent_threads: grouping by thread, keyword filter, Alex only. Fake Feishu, no network."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gideon.connectors import feishu_threads as T
from gideon.core.executor import BeforeEffectError


def msg(mid, thread, sender_type, text, ts):
    return {"message_id": mid, "thread_id": thread, "msg_type": "text", "create_time": str(ts),
            "sender": {"sender_type": sender_type, "id": "x"}, "body": {"content": json.dumps({"text": text})}}


class FakeFs:
    def __init__(self):
        self.items = [msg("m1", "t1", "user", "明天钢琴课几点", 100), msg("m2", "t1", "app", "今天天气晴", 101),
                      msg("m3", "t2", "user", "开灯", 200)]

    def get_message_raw(self, mid):
        return {"chat_id": "oc_dm"}

    def list_chats(self):
        return ["oc_dm", "oc_grp"]

    def chat_messages(self, cid, *, start, limit=100):
        return list(self.items) if cid == "oc_dm" else []


@pytest.fixture(autouse=True)
def seen(tmp_path, monkeypatch):
    (tmp_path / "feishu").mkdir()
    (tmp_path / "feishu" / "seen.json").write_text(json.dumps(["om_a"]))
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))


def run(params=None, actor="alex"):
    return T.recent_threads(params or {}, SimpleNamespace(actor=actor), fs=FakeFs(), now=lambda: 1000)


def test_groups_by_thread_with_roles_newest_first():
    # Fails if messages are not grouped by thread or the bot/human role marker is lost
    r = run()
    assert r["count"] == 2 and r["chats"] == 2 and [t["thread"] for t in r["threads"]] == ["t2", "t1"]
    assert [m["role"] for m in r["threads"][1]["messages"]] == ["human", "bot"]


def test_keyword_filters_threads():
    assert [t["thread"] for t in run({"keyword": "钢琴"})["threads"]] == ["t1"]


def test_owner_only_and_bad_params():
    # Fails if the actor check is removed (Sam could read Alex's conversations via Elsa)
    with pytest.raises(BeforeEffectError, match="Only Alex"):
        run(actor="sam")
    with pytest.raises(BeforeEffectError):
        run({"bot": "evil"})
    with pytest.raises(BeforeEffectError):
        run({"hours": "abc"})


def test_registered_with_handler():
    from gideon.config import registry
    cap = registry().capability("feishu.recent_threads")
    assert cap and cap.kind == "read" and getattr(T, cap.handler.split(":")[1])
