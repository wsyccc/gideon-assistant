# -*- coding: utf-8 -*-
"""Elsa conversation memory: idempotent archive / rolling-summary slimming / prompt cap / cross-thread retrieval / void on correction.
DB = pgdb throwaway PG; model and embeddings are fakes. Message texts are Chinese family chat (by design)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

from gideon.dev import backlogdb as BD  # noqa: E402
from gideon.gateway import convomem as CM  # noqa: E402


def emb(texts):
    out = []
    for t in texts:
        v = [0.0] * 64
        for a, b in zip(t, t[1:]):
            v[(ord(a) * 31 + ord(b)) % 64] += 1.0
        out.append(v)
    return out


@pytest.fixture
def mem(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return CM.Memory(c.pg("gideon_rw", name), embedder=emb)


def turns(n, prefix="发言"):
    out = []
    for i in range(n):
        out.append({"message_id": f"m{i}", "role": "user" if i % 2 == 0 else "bot", "speaker": "Alex" if i % 2 == 0 else "Gideon",
                    "text": f"{prefix}{i}:" + "说了很多很多的话 " * 20})
    return out


GOOD = json.dumps({"summary": "家长会定在 10-29 15:30,Mia 周五至周日参加夏令营。",
                   "facts": [{"fact": "家长会 10-29 15:30", "owner": "Alex", "domain": "school"},
                             {"fact": "Mia 周五至周日参加夏令营", "owner": "Mia", "domain": "other"}]}, ensure_ascii=False)


def test_archive_idempotent_and_tool_result_summarised(mem):
    # Fails if: replay writes duplicate rows, or full tool output lands in the turn instead of summary + archive id
    big = {"status": "succeeded", "receipt": {"result": {"events": ["x" * 50] * 400}}}
    t = [{"message_id": "a", "role": "bot", "speaker": "Gideon", "text": "查到了",
          "tools": [{"capability": "calendar.events", "args": "{}", "status": "succeeded", "result": big}]}]
    assert mem.archive("th1", t) == 1
    assert mem.archive("th1", t) == 0
    assert mem.count("th1") == 1
    tool = json.loads(mem.pg.run("SELECT tools FROM gideon.convo_turn WHERE thread_key = 'th1';"))[0]
    assert len(tool["summary"]) < 400 and tool["archive_id"].startswith("tr-")
    assert len(mem.tool_result(tool["archive_id"])) > 5000


def test_rollup_summary_prompt_shrinks_and_is_capped(mem):
    # Fails if: no rollup / prompt lacks the summary / total length over cap
    mem.archive("th1", turns(30))
    assert mem.rollup("th1", lambda m: GOOD) == {"rolled": 24, "facts": 2, "upto": mem.turns("th1")[23]["id"]}
    assert mem.rolled_ids("th1") == {f"m{i}" for i in range(24)}
    recent = [f"{t['speaker']}: {t['text']}" for t in mem.turns("th1", after=mem.summary("th1")["upto"])]
    full = "\n".join(f"{t['speaker']}: {t['text']}" for t in mem.turns("th1"))
    used = []
    block = CM.build_block(mem, "th1", "家长会几点", recent, budget=2500, used_facts=used)
    assert "家长会定在 10-29 15:30" in block and len(block) <= 2500 and len(block) < len(full) / 2
    assert used                                                                  # cross-thread facts injected and their ids recorded
    tiny = CM.build_block(mem, "th1", "家长会几点", recent, budget=900)
    assert len(tiny) <= 900 and "滚动摘要" in tiny


def test_rollup_needs_threshold_and_local_model(mem):
    # Fails if: rollup below threshold, or a summary is written when the model fails / returns garbage (no retry later)
    mem.archive("th1", turns(5))
    assert mem.rollup("th1", lambda m: GOOD) is None
    mem.archive("th2", turns(30))

    def boom(m):
        raise RuntimeError("qwen down")
    assert mem.rollup("th2", boom) is None and mem.rollup("th2", lambda m: "不是 json") is None
    assert mem.summary("th2")["upto"] == 0
    assert CM.parse_rollup('{"summary": "", "facts": []}') is None


def test_cross_thread_fact_retrieval_and_owner_filter(mem):
    # Fails if: facts are visible only in their original thread, or the owner filter is broken
    mem.archive("th-school", turns(30, "书展"))
    mem.rollup("th-school", lambda m: GOOD)
    hits = mem.facts("Mia 夏令营")
    assert [h["fact"] for h in hits][:1] == ["Mia 周五至周日参加夏令营"] and hits[0]["thread_key"] == "th-school"
    assert [h["owner"] for h in mem.facts("家长会 夏令营", owner="Alex")] == ["Alex"]
    assert mem.facts("完全无关的火星天气") == [] or all(h["kw"] == 0 for h in mem.facts("完全无关的火星天气"))


def test_negation_voids_injected_facts_and_search_skips_them(mem):
    # Fails if: facts negated by "不对" ("wrong") are still retrieved, or an ordinary message voids facts
    mem.archive("th-school", turns(30))
    mem.rollup("th-school", lambda m: GOOD)
    ids = [h["id"] for h in mem.facts("家长会")]
    assert ids
    mem.archive("other", [{"message_id": "q", "role": "bot", "speaker": "Gideon", "text": "家长会 10-29", "fact_ids": ids}])
    assert mem.void_after_negation("other", "好的谢谢") == 0 and mem.facts("家长会")
    assert mem.void_after_negation("other", "不对,是 10-30") == len(ids)
    assert not [h for h in mem.facts("家长会") if h["id"] in ids]


def test_is_negation_only_leading_words():
    assert CM.is_negation("不对,是周四") and CM.is_negation("错了") and not CM.is_negation("我觉得不对劲但先这样")


def test_old_turn_snippets_only_from_rolled_part(mem):
    # Fails if: snippet retrieval returns turns still in the recent window (duplicates), or omits tool archive ids
    mem.archive("th1", turns(30, "书展"))
    mem.pg.run("UPDATE gideon.convo_turn SET body = '书展 周三 10 点开始' WHERE message_id = 'm3';")
    mem.rollup("th1", lambda m: GOOD)
    got = mem.old_turns("th1", "书展 周三")
    assert got and all(s["id"] <= mem.summary("th1")["upto"] for s in got) and "周三" in got[0]["text"]


def test_bot_build_context_uses_memory_and_remember_archives(mem):
    # Fails if: the bot still uses only compress_history (summary never reaches the prompt), or the reply is not archived
    from feishu_bot import bot as B

    class FS:
        def thread_messages(self, tid, limit=40):
            return [{"id": f"m{i}", "from_bot": i % 2 == 1, "text": t["text"]} for i, t in enumerate(turns(30))]

    ev = {"message_id": "new", "thread_id": "t", "text": "家长会几点", "sender": "x"}
    B.remember(mem, FS(), ev, "th1", "Alex", "10-29 15:30", [], [], lambda m: GOOD)
    assert mem.count("th1") == 32 and mem.summary("th1")["rolled"] > 0
    ctx = B.build_context(FS(), {**ev, "message_id": "new2"}, "Alex", mem=mem, key="th1")
    assert "滚动摘要" in ctx and len(ctx) <= B.CONTEXT_CHARS + 600
    assert "发言0:" not in ctx                                     # rolled-up turns are no longer included verbatim
    broken = B.build_context(FS(), ev, "Alex", mem=type("Dead", (), {"rolled_ids": lambda *a: 1 / 0})(), key="th1")
    assert "话题上下文" in broken                                  # DB down: fall back to old compression, no exception
