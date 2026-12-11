# -*- coding: utf-8 -*-
"""Escalation tier delegating non-school read-only capabilities + quote verification (design doc: docs/design/answer-effort-domains.md).
Split out of test_answer_domains.py (read-pack budget); result shapes come from real server runs of read-only capabilities."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
DA = importlib.import_module("feishu_bot.deepanswer")
reg = T.reg
DATA = importlib.import_module("feishu_bot.test_answer_domains").DATA


# -------------------------------------------------------------- escalation tier delegates non-school read-only capabilities

def _res(data, backend="codex"):
    from types import SimpleNamespace as N
    return N(ok=True, data=data, backend=backend, text=json.dumps(data, ensure_ascii=False))


def test_escalate_reads_non_school_capabilities_and_verifies_quotes(reg):
    # Red when: the escalation tier only allows school / calendar / web (old READ_PREFIXES) -> idle / invest / HA / audits unreadable;
    # seeding still searches Klasso with the question; non-school results lack a results list -> quotes cannot be verified
    runs, reads = [], []

    def fake_run(task, chain):
        runs.append(task.prompt)
        if len(runs) == 1:
            return _res({"answer": "", "reads": [{"cap": "ha.find_entities", "params": {"query": "tesla"}}]})
        return _res({"answer": "车在家,电量 80%。", "sure": True,
                     "evidence": [{"source": "HA", "date": "", "quote": "sensor.tesla_battery_level 80"},
                                  {"source": "HA", "date": "", "quote": "tesla is at the supercharger downtown"}]})

    def read_fn(cap, params):
        reads.append((cap, params))
        return DATA[cap]
    out = DA.escalate("特斯拉现在在哪充电", "ctx", "不确定", [], reg=reg, read_fn=read_fn, run=fake_run,
                      seed=("ha.find_entities", "ha.entity_state"))
    assert reads == [("ha.find_entities", {"query": "tesla"})]           # entity_state requires entity_id, which code cannot supply, so no seed
    assert "school.klasso_search" not in [c for c, _ in reads]
    assert "特斯拉" in runs[0] and "ha.find_entities" in runs[0] and "不许向家长要材料" in runs[0]
    assert "依据:HA 实体查找 2026-11-15「sensor.tesla_battery_level 80」" in out and "supercharger" not in out


def test_read_caps_cover_all_enabled_reads_except_deny(reg):
    # Red when: the delegate table misses non-school read-only caps, or includes arbitrary email / family DMs / Muse-only / write caps
    caps = DA.read_caps(reg)
    assert {"idle.list", "invest.trades", "ha.find_entities", "ha.entity_state", "netsec.status", "hosts.reachability",
            "nas.health", "school.klasso_search", "calendar.events", "web.search"} <= set(caps)
    assert not set(caps) & {"gmail.read_thread", "feishu.recent_threads", "idle.floor_check", "gmail.send_reply", "idle.register"}
    assert all(c.kind == "read" and c.enabled for c in caps.values())


def test_seed_with_query_and_no_params():
    # Red when: seed reads ignore capability params (idle.list and netsec.status take none, query-capable ones get keywords)
    from gideon.config import load
    caps = DA.read_caps(load(check_handlers=False))
    got = DA.valid_reads([], caps, "248 那台电脑", seed=True, seed_caps=("netsec.status", "hosts.reachability", "ha.entity_state"))
    assert got == [("netsec.status", {}), ("hosts.reachability", {})]


def test_items_of_generic_lists_and_skip_program_fields():
    # Red when: non-school result items cannot be extracted (quotes unverifiable); program-echoed query / message counted as quotes
    items = DA.items_of("invest.trades", {"group": "month", "query": "我自己编的原话 abcdefgh", "message": "程序说明 xyzxyzxyz",
                                          "summary": [{"key": "2026-11", "buy_amount": 1500.0}]})
    texts = " ".join(i["text"] for i in items)
    assert "2026-11 1500.0" in texts or ("2026-11" in texts and "1500.0" in texts)
    assert "abcdefgh" not in texts and "xyzxyzxyz" not in texts
    # School results still only count results items
    assert DA.items_of("school.klasso_search", {"instruction": "do X please now", "results": []}) == []

def test_presence_people_are_evidence_and_seed_reads_capped():
    # Red when: `people` is globally skipped as "email recipients" -> ha.presence who-is-home quotes unverifiable;
    # multi-domain seeding exceeds MAX_READS in one round
    items = DA.items_of("ha.presence", {"people": [{"entity_id": "person.alex", "state": "home"}], "note": "程序说明 abcdefgh"})
    assert any("person.alex home" in i["text"] for i in items) and not any("abcdefgh" in i["text"] for i in items)
    from gideon.config import load
    caps = DA.read_caps(load(check_handlers=False))
    many = tuple(c for c in caps if not any(p.required for p in caps[c].params))
    assert len(many) > DA.MAX_READS
    got = DA.valid_reads([{"cap": "web.search", "params": {"query": "x"}}], caps, "q", seed=True, seed_caps=many)
    assert len(got) == DA.MAX_READS
