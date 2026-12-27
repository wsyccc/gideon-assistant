# -*- coding: utf-8 -*-
"""Deals knowledge base: model-synthesized node summaries (src/gideon/deals/nodepage.py) -- code checks what the model returns (valid ids / amounts with units / dates /
deadlines / links / relative times / referral codes / not-yet-started), tiers Codex -> Claude, only checked pages land in deals_node.page, Elsa gets it only when the hash matches at read time,
reuse when materials are unchanged, failure counting, ops entry and scheduler wiring. The DB is the throwaway PG from tests/pgtmp.py; model / clock are injected fakes; no network."""
from __future__ import annotations

import importlib.util
import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon.agents.base import AgentResult, Attempt
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.deals import kb as K
from gideon.deals import nodepage as NP
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)        # daytime 11-20 local
TODAY = date(2026, 11, 20)
D = timedelta(days=1)
spec = importlib.util.spec_from_file_location("deals_kbctl_np", ROOT / "services" / "deals_kb" / "kbctl.py")
KC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(KC)


@pytest.fixture
def kb(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return K.KB(c.pg("gideon_rw", name))


class Runner:
    """Fake runner: returns `outs` in order (dict = valid JSON; str = failure status for that tier; callable = computed from the task) and records each tier/task called."""

    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, task, chain):
        self.calls.append((chain, task))
        out = self.outs.pop(0)
        if callable(out):
            out = out(task)
        if isinstance(out, str):
            return AgentResult(ok=False, attempts=[Attempt(chain[0], out, "x")])
        return AgentResult(ok=True, backend=chain[0], data=out, attempts=[Attempt(chain[0], "ok")])


def agent(*outs):
    r = Runner(*outs)
    return NP.make_agent(run_agent_fn=r, log=lambda m: None), r


def iphone(**kw):
    o = {"node": "telecom/rogers", "merchant": "Rogers", "title": "携号转网送 iPhone 16 月供减 $20", "reward": "月供减 $20",
         "conditions": "2 年合约", "end_day": "2026-11-30", "regions": ["CA"],
         "steps": {"apply": "在 Rogers 官网选携号转网", "caveats": "要签 2 年合约"}}
    o.update(kw)
    return o


def credit(**kw):
    o = {"node": "telecom/rogers", "merchant": "Rogers", "title": "新开户送 $100 话费", "reward": "$100 话费",
         "conditions": "月费 $50 以上的套餐", "regions": ["CA"], "steps": {"apply": "门店开新户"}}
    o.update(kw)
    return o


def src(url="https://forums.redflagdeals.com/rogers-iphone-1", at=NOW - 2 * D, **kw):
    return {"url": url, "kind": "forum", "title": "Rogers deal", "posted_at": at.isoformat(), **kw}


def two(kb):
    a = kb.put(iphone(), src(), now=NOW)["offer"]
    b = kb.put(credit(), src("https://forums.redflagdeals.com/rogers-credit-2", at=NOW - 1 * D), now=NOW)["offer"]
    return K.ref(a), K.ref(b)


def good(a, b):
    return {"plays": [
        {"name": "携号转网月供减免", "refs": [a], "gain": "每月月供减 $20", "how": "1. 在 Rogers 官网选携号转网;2. 签合约",
         "risks": "要签 2 年合约", "conflicts": []},
        {"name": "新户送话费", "refs": [b], "gain": "送 $100 话费,约为月费门槛 $50 的 200%", "how": "门店开新户",
         "risks": "原文没写截止日期,只有一个来源", "conflicts": []}],
        "overview": f"现在最划算的是〔{a}〕携号转网月供减 $20"}


def from_prompt(task) -> dict:
    """Build a valid reply from the ids given in the prompt (for the scheduler wiring test, where ids are not known in advance)."""
    block = task.prompt.split("<<<条目", 1)[1].split("条目>>>", 1)[0]          # the prompt template's example also contains "ref": "O3"
    refs = sorted(set(re.findall(r'"ref": "(O\d+)"', block)))
    return {"plays": [{"name": "携号转网", "refs": refs, "gain": "原文没写具体金额", "how": "携号转网到 Rogers", "risks": "只有一个来源",
                       "conflicts": []}], "overview": ""}


# ---------------------------------------------------------------- code check (no DB: materials built in the entries format)

def row(oid, **kw):
    o = {"id": oid, "version": 1, "node": "telecom/rogers", "status": "active", "status_reason": "", "merchant": "Rogers",
         "title": "Amex Cobalt 开卡奖励", "reward": "$200 返现", "conditions": "3 个月内消费 $3,000,年费 $50", "content": "",
         "end_day": "2026-11-30", "start_day": None, "last_seen": "2026-11-18T20:00:00+00:00", "first_seen": "2026-11-10T20:00:00+00:00",
         "steps": {"apply": "官网申请", "link": "推荐码 COBALT200"}, "flags": [], "credibility": 2, "regions": ["CA"], "reward_cad": 200}
    o.update(kw)
    return o


def ents_of(*rows, hist=(), srcs=None):
    srcs = srcs if srcs is not None else [{"offer_id": r["id"], "url": f"https://x.example/{r['id']}", "kind": "forum",
                                           "posted_at": "2026-11-10T20:00:00+00:00", "fetched_at": "2026-11-10T21:00:00+00:00"}
                                          for r in rows]
    return NP.entries(list(rows), srcs, list(hist), TODAY)


def play(refs, **kw):
    p = {"name": "开卡奖励", "refs": refs, "gain": "开卡返 $200", "how": "官网申请", "risks": "要消费满额", "conflicts": []}
    p.update(kw)
    return p


def test_check_accepts_good_page_and_derived_gain():
    # Fails if: legitimate forms -- net gain (reward - annual fee) / return % (reward / spend threshold) / referral code / seen date / deadline -- are rejected (wasted model round)
    es = ents_of(row(3))
    for gain in ("开卡返 $200,扣年费 $50 净赚 $150", "返 $200 ÷ 消费 $3,000 约 6.7%", "约 7%(200 ÷ 3000)"):
        assert NP.check({"plays": [play(["O3"], gain=gain)], "overview": ""}, es) is None, gain
    p = play(["O3"], how="官网申请,推荐码 COBALT200,11月30日截止", risks="11月18日看到的;截止 2026-11-30")
    assert NP.check({"plays": [p], "overview": "最值得撸的是〔O3〕"}, es) is None


@pytest.mark.parametrize("field,text,why", [
    ("gain", "开卡返 $250", "金额"),                       # invented amount
    ("gain", "开卡返 200 积分", "金额"),                    # unit changed ($ -> points)
    ("gain", "净赚 $160", "金额"),                         # not the sum / difference of two source amounts
    ("gain", "约 10%", "金额"),                            # percentage not derivable
    ("how", "12月15日前申请", "日期"),                      # not a date this entry knows
    ("how", "截止 11月18日", "截止日"),                     # the date next to "deadline" is a seen date, not the deadline
    ("how", "11月18日截止", "截止日"),                      # prefix form is checked too (11-18 is a seen date)
    ("how", "官网 https://www.americanexpress.com 申请", "链接"),
    ("how", "去 www.amex.ca 申请", "链接"),
    ("risks", "还剩 3 天", "相对时间"),
    ("risks", "下周截止", "相对时间"),
    ("how", "推荐码 COBALT300", "码"),
    ("risks", "跟〔O9〕一起办", "O9"),                      # cites another entry
])
def test_check_rejects_unsupported_text(field, text, why):
    # Fails if: amounts / dates / deadlines / links / relative times / referral codes / ids in the summary are unchecked, so invented content lands in deals_node for Elsa
    es = ents_of(row(3))
    got = NP.check({"plays": [play(["O3"], **{field: text})], "overview": ""}, es)
    assert got and why in got, got


def test_check_refs_must_be_valid_and_cover_every_entry_once():
    # Fails if: a summary citing expired / out-of-store ids, missing active entries, or putting one entry into two plays passes
    es = ents_of(row(3), row(4, title="Amex Gold 开卡", reward="$300 返现"))
    assert "O5" in NP.check({"plays": [play(["O3", "O5"]), play(["O4"])], "overview": ""}, es)        # O5 is not among the active entries
    assert "没归进" in NP.check({"plays": [play(["O3"])], "overview": ""}, es)
    assert "两个 play" in NP.check({"plays": [play(["O3"]), play(["O3", "O4"])], "overview": ""}, es)
    assert "两遍" in NP.check({"plays": [play(["O3", "o3"]), play(["O4"])], "overview": ""}, es)
    # amounts in a play are checked only against entries it cites itself (never backed by $300 from another play's entry)
    assert "金额" in NP.check({"plays": [play(["O3"], gain="返 $300"), play(["O4"], gain="返 $300")], "overview": ""}, es)
    assert NP.check({"plays": [play(["O3"]), play(["O4"], gain="返 $300")], "overview": ""}, es) is None
    for bad in ({}, {"plays": []}, {"plays": [play(["O3"])] * 6}, {"plays": "x"}, []):
        assert NP.check(bad, es)


def test_check_conflicts_use_history_and_source_days():
    # Fails if: an older conflicting claim (prior value from change history) is rejected as invented / arbitrary dates pass / citing another play's entry passes
    hist = [{"id": 9, "offer_id": 3, "event": "updated", "at": "2026-11-18T20:00:00+00:00", "reason": "来源 https://x.example/new",
             "before": {"reward": "$170 返现"}, "after": {"reward": "$200 返现"}}]
    srcs = [{"offer_id": 3, "url": "https://x.example/old", "kind": "forum", "posted_at": "2026-11-10T20:00:00+00:00",
             "fetched_at": "2026-11-10T21:00:00+00:00"},
            {"offer_id": 3, "url": "https://x.example/new", "kind": "official", "posted_at": "2026-11-17T20:00:00+00:00",
             "fetched_at": "2026-11-17T21:00:00+00:00"}]
    es = ents_of(row(3), hist=hist, srcs=srcs)
    assert es[0]["history"] == [{"day": "2026-11-17", "changed": {"reward": ["$170 返现", "$200 返现"]}}]   # change date = the source that brought the change
    says = [{"ref": "O3", "day": "2026-11-10", "text": "返 $170"}, {"ref": "O3", "day": "2026-11-17", "text": "返 $200"}]
    ok = {"plays": [play(["O3"], conflicts=[{"what": "奖励金额", "says": says}])], "overview": ""}
    assert NP.check(ok, es) is None
    bad_day = json.loads(json.dumps(ok))
    bad_day["plays"][0]["conflicts"][0]["says"][0]["day"] = "2026-11-12"
    assert "day" in NP.check(bad_day, es)
    bad_day["plays"][0]["conflicts"][0]["says"][0]["day"] = "2026-02-30"            # a bogus date must not crash the check
    assert "真日期" in NP.check(bad_day, es)
    bad_money = json.loads(json.dumps(ok))
    bad_money["plays"][0]["conflicts"][0]["says"][0]["text"] = "返 $175"
    assert "金额" in NP.check(bad_money, es)
    bad_money["plays"][0]["conflicts"][0]["says"][0]["text"] = "返 $150"          # = $200 - $50: claims must be quoted as-is, never computed
    assert "原样" in NP.check(bad_money, es)
    one = json.loads(json.dumps(ok))
    one["plays"][0]["conflicts"][0]["says"] = says[:1]
    assert "2–3" in NP.check(one, es)
    # historical prior values only count under conflicts: the gain field must not use an old amount as current
    assert "金额" in NP.check({"plays": [play(["O3"], gain="开卡返 $170")], "overview": ""}, es)


def test_check_not_started_and_caps(monkeypatch):
    # Fails if: a not-yet-started entry is summarized as "available now" / over-length passes
    es = ents_of(row(3, start_day="2026-12-01"))
    assert es[0]["not_started"] and "12月1日才开始" in es[0]["status_note"]
    assert "开始" in NP.check({"plays": [play(["O3"], how="现在就可以申请")], "overview": ""}, es)
    assert NP.check({"plays": [play(["O3"], how="12月1日开始后官网申请")], "overview": ""}, es) is None
    assert "太长" in NP.check({"plays": [play(["O3"], how="官网申请" * 100)], "overview": ""}, es)
    monkeypatch.setattr(NP, "MODEL_TEXT_MAX", 20)
    assert "超过" in NP.check({"plays": [play(["O3"])], "overview": ""}, es)


def test_entries_scrub_secrets_before_cloud():
    # Fails if: secret-shaped strings in entry text are sent to the cloud prompt as-is
    es = ents_of(row(3, content="用 token=abcdef1234567890" "abcdef1234567890 登录"))
    p = NP.prompt("电信 › Rogers", "telecom/rogers", es, TODAY)
    assert "abcdef1234567890" "abcdef1234567890" not in p and "O3" in p and "今天 2026-11-20" in p


# ---------------------------------------------------------------- model tiers

def test_agent_retries_with_reason_then_falls_to_claude():
    # Fails if: invalid output retried without the reason / two rejections on one tier do not fall through / an unavailable tier keeps being retried / Qwen used
    es = ents_of(row(3))
    bad = {"plays": [play(["O3"], gain="开卡返 $999")], "overview": ""}
    ag, r = agent(bad, bad, "unavailable", {"plays": [play(["O3"])], "overview": ""})     # the middle agy tier is unavailable
    data, by, note, judged = ag(NP.prompt("t", "telecom/rogers", es, TODAY), lambda d: NP.check(d, es))
    assert data is not None and by == "claude" and judged and [c[0] for c in r.calls] == [("codex",), ("codex",), ("agy",), ("claude",)]
    assert "被代码核对打回" in r.calls[1][1].prompt and "$999" in r.calls[1][1].prompt
    assert all(c[1].tools == "none" and c[1].name == "deals-node-page" for c in r.calls)
    ag, r = agent("rate_limited", "rate_limited", {"plays": [play(["O3"])], "overview": ""})
    data, by, _, _ = ag("x", lambda d: NP.check(d, es))
    assert by == "claude" and [c[0] for c in r.calls] == [("codex",), ("agy",), ("claude",)]
    ag, r = agent("unavailable", "rate_limited", "unavailable")
    assert ag("x", lambda d: NP.check(d, es)) [::3] == (None, False)          # no tier available: not judged (not counted)
    ag, r = agent("unknown", "unknown", "unknown")                            # pool verdict unreachable: cannot judge either (not counted)
    assert ag("x", lambda d: NP.check(d, es)) [::3] == (None, False) and len(r.calls) == 3
    ag, r = agent("timeout", "unavailable", "unavailable")
    assert ag("x", lambda d: NP.check(d, es))[3] is True                      # actually ran and timed out: counts as judged


def test_agent_stops_at_deadline_and_caps_attempt_timeout():
    # Fails if: summary keeps calling the model past the round's time budget (holding ingest.lock, next collection skipped) / single-call timeout not clamped to the remaining time
    es = ents_of(row(3))
    t = [1000.0]
    r = Runner({"plays": [play(["O3"], gain="开卡返 $999")], "overview": ""})
    ag = NP.make_agent(run_agent_fn=r, log=lambda m: None, clock=lambda: t[0])

    def check(d):
        t[0] += 200                                    # this call took 200 seconds
        return NP.check(d, es)
    data, by, note, judged = ag("x", check, deadline=1000.0 + 250)
    assert data is None and judged and "out of time" in note and len(r.calls) == 1 and r.calls[0][1].timeout_sec == 250
    out = NP.run(None, None, now=NOW, max_n=0, max_tries=2)          # max_n 0 = disabled: does not even touch the DB
    assert out["written"] == [] and out["ready"] is True


# ---------------------------------------------------------------- store / choose at read time

def test_run_writes_checked_page_and_elsa_reads_it(kb, tmp_path, monkeypatch):
    # Fails if: model summary not stored in deals_node / stored but deals.search (called by Elsa via the executor) still returns the code summary / page lacks the code-column deadline
    a, b = two(kb)
    ag, r = agent(good(a, b))
    out = NP.run(kb, ag, now=NOW, max_n=2, max_tries=2, log=lambda m: None)
    assert [x["node"] for x in out["written"]] == ["telecom/rogers"] and out["written"][0]["by"] == "codex"
    page = kb.node_pages(["telecom/rogers"])["telecom/rogers"]
    assert page["page_by"] == "codex" and page["page_hash"] == kb._items_hash(*kb.node_view("telecom/rogers", now=NOW))
    text = page["page"]
    assert "【有哪些毛可撸】" in text and "携号转网月供减免" in text and "约为月费门槛 $50 的 200%" in text
    assert f"〔{a}〕携号转网送 iPhone 16 月供减 $20:月供减 $20;截止 11月30日" in text          # deadline is a code column, never left to the model
    assert "没写截止日期" in text and "【最近更新】" in text and "新收录" in text
    assert kb.node_rows()["telecom/rogers"]["summary"] != text                               # code summary still present (fallback)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    ex = Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    got = ex.execute("deals.search", {"node": "telecom/rogers"}, principal_kind="cli", principal_id="alex")
    n = got.receipt.result["nodes"][0]
    assert got.status == "succeeded" and n["summary_by"] == "model" and n["summary"] == text
    # another round: the stored page was written from this same batch, so the model is not called again
    assert NP.run(kb, ag, now=NOW, max_n=2, max_tries=2, log=lambda m: None)["pending"] == 0 and len(r.calls) == 1


def test_read_time_falls_back_to_code_summary_when_items_change_or_expire(kb):
    # Fails if: entries change after the model summary is written / reach their deadline, and Elsa still reads the stale page (expired shown as active, new entries missing)
    a, b = two(kb)
    ag, _ = agent(good(a, b))
    NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert kb.search(node="telecom/rogers", now=NOW)["nodes"][0]["summary_by"] == "model"
    late = kb.search(node="telecom/rogers", now=NOW + 12 * D)["nodes"][0]           # deadline 11-30, read on 12-02
    assert late["summary_by"] == "code" and "已过期" in late["summary"]
    kb.put(iphone(reward="月供减 $30"), src("https://www.rogers.com/iphone", kind="official", at=NOW - D / 2), now=NOW)
    n = kb.search(node="telecom/rogers", now=NOW)["nodes"][0]
    assert n["summary_by"] == "code" and "月供减 $30" in n["summary"]


def test_materials_unchanged_reuses_checked_result_without_model(kb):
    # Fails if: a refetch of the same source (version +1, same content) calls Codex again / reuse skips re-check or does not store the new hash (Elsa stays on the code summary)
    a, b = two(kb)
    ag, r = agent(good(a, b))
    NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    kb.put(iphone(), src(), now=NOW + D / 4)                                        # same source, same content: only the version advances
    out = NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert [x["node"] for x in out["reused"]] == ["telecom/rogers"] and len(r.calls) == 1
    assert kb.search(node="telecom/rogers", now=NOW)["nodes"][0]["summary_by"] == "model"


def test_failures_counted_per_items_until_limit_then_retry_on_change(kb):
    # Fails if: the model is called every round when writing fails (quota burned) / failure count not keyed to this batch (no retry after entries change) / failure stores a half page
    a, b = two(kb)
    ag, r = agent("unavailable", "rate_limited", "unavailable")  # tier unavailable: not counted (otherwise after two rate-limited rounds it never retries while entries stay the same)
    out = NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert out["failed"][0]["counted"] is False and kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page_tries"] == 0
    ag, r = agent("unknown", "unknown", "unknown")              # pool verdict unreachable: not counted either
    out = NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert out["failed"][0]["counted"] is False and kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page_tries"] == 0
    ag, r = agent(*(["timeout"] * 6))                           # each of the three tiers times out once per round (codex → agy → claude)
    for _ in range(2):
        out = NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
        assert [x["node"] for x in out["failed"]] == ["telecom/rogers"] and out["failed"][0]["counted"]
    row = kb.node_pages(["telecom/rogers"])["telecom/rogers"]
    assert row["page_tries"] == 2 and row["page"] == "" and "timeout" in row["page_note"]
    assert NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)["pending"] == 0 and len(r.calls) == 6
    assert kb.search(node="telecom/rogers", now=NOW)["nodes"][0]["summary_by"] == "code"
    kb.put(credit(steps={"apply": "门店或官网开新户"}), src("https://www.rogers.com/credit", kind="official", at=NOW - D / 2), now=NOW)
    ag2, _ = agent(good(a, b))
    out = NP.run(kb, ag2, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert out["written"] and kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page_tries"] == 0


def test_items_changed_during_generation_not_written(kb):
    # Fails if: new entries arrive while the model is writing, and the page covering the old entries is still stored
    a, b = two(kb)

    def slow(task):
        kb.put(credit(title="新开户送 $150 话费", reward="$150 话费"), src("https://forums.redflagdeals.com/rogers-150", at=NOW - D / 4),
               now=NOW)
        return good(a, b)
    ag, _ = agent(slow)
    out = NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    assert out["skipped"] and not out["written"] and kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page"] == ""


def test_not_migrated_skips_model_and_readback_mismatch_is_unknown(kb, monkeypatch):
    # Fails if: the model is called when migration 0026 has not run (cannot store, wasted quota) / read-back mismatch treated as written
    two(kb)
    ag, r = agent()
    monkeypatch.setattr(kb, "page_ready", lambda: False)
    assert NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)["ready"] is False and r.calls == []
    monkeypatch.undo()
    with pytest.raises(K.UnknownWrite):
        monkeypatch.setattr(kb, "node_pages", lambda ids: {"telecom/rogers": {"page_hash": "x", "page": ""}})
        kb.write_page("telecom/rogers", "页", "h", by="codex", raw={}, input_hash="i", now=NOW)


def test_page_ready_reads_real_column(kb, pgdb):
    # Fails if: migration has run but is judged not run (model summary never written)
    assert kb.page_ready() is True


def test_search_caps_model_pages_per_query(kb, monkeypatch):
    # Fails if: a category-level query gives Elsa every node's full model page (context blowup) / the chosen node is not the one with the most active entries
    a, b = two(kb)
    c = K.ref(kb.put({"node": "telecom/bell", "merchant": "Bell", "title": "Bell 携号转网送 $50", "reward": "$50", "end_day": "2026-11-30",
                      "regions": ["CA"]}, src("https://forums.redflagdeals.com/bell-1"), now=NOW)["offer"])
    ag, _ = agent(good(a, b), {"plays": [play([c], name="携号转网", gain="送 $50", how="携号转网", risks="只有一个来源")], "overview": ""})
    NP.run(kb, ag, now=NOW, max_n=2, max_tries=2, log=lambda m: None)
    monkeypatch.setattr(K, "DIGEST_NODES_MAX", 1)
    got = {n["node"]: n["summary_by"] for n in kb.search(node="telecom", now=NOW)["nodes"]}
    assert got == {"telecom/rogers": "model", "telecom/bell": "code"}


# ---------------------------------------------------------------- ops entry / scheduler wiring / config

def test_kbctl_summarize_dry_run_force_and_write(kb, capsys, monkeypatch):
    # Fails if: --dry-run writes / full page not printed / --force without --node rewrites everything / written but not stored / writes off the scheduler host (lock is host-local)
    a, b = two(kb)
    ag, r = agent(good(a, b), good(a, b), good(a, b))
    assert KC._ingest_host() == "server"
    assert KC.main(["summarize"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1 and r.calls == []    # conftest:mac
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    out = io.StringIO()
    assert KC.main(["summarize", "--node", "telecom/rogers", "--dry-run"], kb=kb, now=NOW, out=out, page_agent=ag) == 0
    assert "【有哪些毛可撸】" in out.getvalue() and kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page"] == ""
    assert KC.main(["summarize", "--force"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1
    assert KC.main(["summarize", "--node", "telecom/nope"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1
    assert KC.main(["summarize"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 0
    assert kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page"].startswith("电信 › Rogers综述")
    assert KC.main(["summarize", "--node", "telecom/rogers", "--force"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 0
    assert len(r.calls) == 3


def test_ingest_run_rewrites_node_pages_after_extract(kb, tmp_path):
    # Fails if: scheduled deals-kb-ingest does not rewrite node summaries after extraction / [node_page] max_per_run = 0 still runs
    spec2 = importlib.util.spec_from_file_location("deals_ingest_np", ROOT / "services" / "deals_kb" / "ingest.py")
    IG = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(IG)
    two(kb)
    cfg = IG.load_config()
    assert cfg["node_page"] == {"max_per_run": 2, "max_tries": 2}

    class Store_:
        def todo(self, n, tries):
            return []
    ag, r = agent(from_prompt)
    off = {**cfg, "heat_sources": [], "feeds": [], "node_page": {"max_per_run": 0, "max_tries": 2}}
    res = IG.run(kb=kb, store=Store_(), cfg=off, agent=None, enrich=None, fetch=None, inbox=tmp_path / "kb-inbox.jsonl", now=NOW,
                 page_agent=ag, log=lambda m: None)
    assert "node_pages" not in res and r.calls == []
    on = {**off, "node_page": {"max_per_run": 2, "max_tries": 2}}
    res = IG.run(kb=kb, store=Store_(), cfg=on, agent=None, enrich=None, fetch=None, inbox=tmp_path / "kb-inbox.jsonl", now=NOW,
                 page_agent=ag, log=lambda m: None)
    assert [x["node"] for x in res["node_pages"]["written"]] == ["telecom/rogers"]
    assert kb.search(node="telecom/rogers", now=NOW)["nodes"][0]["summary_by"] == "model"


def test_node_page_config_bounds(tmp_path):
    # Fails if: a bad [node_page] (negative / string / too large) still runs, or a missing section crashes
    p = tmp_path / "k.toml"
    p.write_text("[gate]\nkeywords = []\n")
    assert NP.load_config(p) == {"max_per_run": 0, "max_tries": 1}
    for bad in ("max_per_run = -1\nmax_tries = 2", "max_per_run = 'x'\nmax_tries = 2", "max_per_run = 2\nmax_tries = 9"):
        p.write_text(f"[node_page]\n{bad}\n")
        with pytest.raises(NP.PageConfigError):
            NP.load_config(p)


# ---------------------------------------------------------------- review regressions (1)

def test_derived_amounts_must_start_from_reward():
    # Fails if: any difference of two source amounts counts as "net gain" (spend threshold $500 - annual fee $50 = $450 is invented) / percentage numerator is not the reward
    es = ents_of(row(3, conditions="消费 $500,年费 $50"))
    assert "金额" in NP.check({"plays": [play(["O3"], gain="净赚 $450")], "overview": ""}, es)
    assert "金额" in NP.check({"plays": [play(["O3"], gain="年费占消费约 10%")], "overview": ""}, es)      # 50 ÷ 500
    assert NP.check({"plays": [play(["O3"], gain="净赚 $150,返现约为消费的 40%")], "overview": ""}, es) is None


def test_clause_citing_a_ref_is_checked_against_that_ref_only():
    # Fails if: [O4]'s deadline / amount attributed to [O3] in the same play passes (checked against the union of the play)
    es = ents_of(row(3), row(4, title="Amex Gold 开卡", reward="$300 返现", end_day="2026-12-31"))
    p = lambda how: {"plays": [play(["O3", "O4"], how=how)], "overview": ""}
    assert "O3" in NP.check(p("〔O3〕12月31日截止;〔O4〕11月30日截止"), es)
    assert "截止日" in NP.check(p("〔O3〕11月18日截止"), es)                   # 11-18 is O3's seen date, not a deadline
    assert NP.check(p("〔O3〕11月30日截止;〔O4〕12月31日截止"), es) is None
    assert "金额" in NP.check(p("〔O3〕返 $300"), es)
    assert NP.check(p("〔O4〕返 $300,〔O3〕返 $200"), es) is None


def test_conflict_what_checked_and_says_bound_to_their_day():
    # Fails if: links / other ids stuffed into conflict titles pass; swapping old/new claims and dates (old claim on the new source's date) passes
    hist = [{"id": 9, "offer_id": 3, "event": "updated", "at": "2026-11-18T20:00:00+00:00", "reason": "来源 https://x.example/new",
             "before": {"reward": "$170 返现"}, "after": {"reward": "$200 返现"}}]
    srcs = [{"offer_id": 3, "url": "https://x.example/old", "kind": "forum", "posted_at": "2026-11-10T20:00:00+00:00",
             "fetched_at": "2026-11-10T21:00:00+00:00"},
            {"offer_id": 3, "url": "https://x.example/new", "kind": "official", "posted_at": "2026-11-17T20:00:00+00:00",
             "fetched_at": "2026-11-17T21:00:00+00:00"}]
    es = ents_of(row(3), hist=hist, srcs=srcs)

    def pg(what, s1, s2):
        says = [{"ref": "O3", "day": "2026-11-10", "text": s1}, {"ref": "O3", "day": "2026-11-17", "text": s2}]
        return {"plays": [play(["O3"], conflicts=[{"what": what, "says": says}])], "overview": ""}
    assert NP.check(pg("奖励金额", "返 $170", "返 $200"), es) is None
    assert "金额" in NP.check(pg("奖励金额", "返 $200", "返 $170"), es)              # swapped
    assert "链接" in NP.check(pg("见 www.amex.ca", "返 $170", "返 $200"), es)
    assert "O9" in NP.check(pg("〔O9〕奖励", "返 $170", "返 $200"), es)


def test_line_separators_flattened_before_storing(kb):
    # Fails if: a U+2028 in the model output is stored as-is -> reading deals_node (node_rows / node_pages, also read by KB.put's summary refresh) raises JSONDecodeError for the batch
    a, b = two(kb)
    d = good(a, b)
    d["plays"][0]["how"] = "1. 官网选携号转网  2. 签合约"
    h = kb._items_hash(*kb.node_view("telecom/rogers", now=NOW))
    kb.write_page("telecom/rogers", "页 第二行 ", h, by="codex", raw=d, input_hash="i", now=NOW)
    got = kb.node_rows()["telecom/rogers"]
    assert got["page"] == "页 第二行 " and " " not in json.dumps(got["page_raw"], ensure_ascii=False)
    kb.page_failed("telecom/rogers", "h2", "codex:不合格( )")
    assert " " not in kb.node_pages(["telecom/rogers"])["telecom/rogers"]["page_note"]
    kb.put(credit(steps={"apply": "门店或官网开新户"}), src("https://www.rogers.com/credit", kind="official", at=NOW - D / 2), now=NOW)


def test_search_result_over_tool_limit_swaps_model_page_back_to_code(kb, monkeypatch):
    # Fails if: the model page pushes the deals.search result over Elsa's tool-result cap (then keys are truncated evenly, cutting offers / answer) / code_summary not given to Elsa
    from gideon.connectors import deals as CD
    from gideon.gateway import slim
    a, b = two(kb)
    ag, _ = agent(good(a, b))
    NP.run(kb, ag, now=NOW, max_n=1, max_tries=2, log=lambda m: None)
    monkeypatch.setattr(CD.L, "start", lambda *a, **k: None)
    res = CD.search({"node": "telecom/rogers"}, None, kb=kb, now=NOW)
    assert res["nodes"][0]["summary_by"] == "model" and "code_summary" not in res["nodes"][0]
    monkeypatch.setattr(slim, "TOOL_LIMIT", len(json.dumps(res, ensure_ascii=False, default=str)) - 1)
    res = CD.search({"node": "telecom/rogers"}, None, kb=kb, now=NOW)
    n = res["nodes"][0]
    assert n["summary_by"] == "code" and "【有哪些毛可撸】" not in n["summary"] and "code_summary" not in n


def test_kbctl_summarize_waits_for_ingest_lock_and_reports_failure(kb, monkeypatch):
    # Fails if: a manual summarize writes while the scheduled task is running (pages overwrite each other) / exits 0 when no model page was written
    import fcntl
    from gideon.deals import raw as R
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    a, b = two(kb)
    ag, r = agent(good(a, b), "unavailable", "unavailable", "unavailable")
    path = R.inbox_path().parent / "ingest.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert KC.main(["summarize", "--node", "telecom/rogers"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1
        assert r.calls == []
        assert KC.main(["summarize", "--node", "telecom/rogers", "--dry-run"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 0
    assert KC.main(["summarize", "--node", "telecom/rogers", "--force"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1


# ---------------------------------------------------------------- review regressions (2)

def test_net_gain_only_subtracts_fees_and_pct_divides_by_threshold():
    # Fails if: "$200 back, spend $100" computed as $100 net gain (the spend buys goods, not a cost) / percentage uses the annual fee as denominator
    es = ents_of(row(3, conditions="消费满 $100,年费 $50"))
    assert "金额" in NP.check({"plays": [play(["O3"], gain="净赚 $100")], "overview": ""}, es)
    assert "金额" in NP.check({"plays": [play(["O3"], gain="返现是年费的 400%")], "overview": ""}, es)
    assert NP.check({"plays": [play(["O3"], gain="扣年费净赚 $150,返现是消费门槛的 200%")], "overview": ""}, es) is None
    en = ents_of(row(3, reward="$200 cash back", conditions="Spend $3,000 in 3 months; annual fee $120"))
    assert NP.check({"plays": [play(["O3"], gain="净赚 $80,约 6.7%")], "overview": ""}, en) is None


def test_ref_alone_in_a_clause_still_governs_the_rest_of_the_sentence():
    # Fails if: in "[O3], $300 back" the later clause is checked against the whole play, attributing O4's reward to O3
    es = ents_of(row(3), row(4, title="Amex Gold 开卡", reward="$300 返现", end_day="2026-12-31"))
    p = lambda how: {"plays": [play(["O3", "O4"], how=how)], "overview": ""}
    for comma in ("，", "、", ", "):                         # full-width comma / enumeration comma / ASCII comma + space
        assert "金额" in NP.check(p(f"〔O3〕{comma}返 $300"), es), repr(comma)
        assert NP.check(p(f"〔O4〕{comma}返 $300。〔O3〕{comma}返 $200"), es) is None, repr(comma)
    assert NP.check(p("〔O3〕消费 $3,000 返 $200"), es) is None                  # thousands separators must not split into "$3"


def test_conflict_day_must_be_a_day_someone_said_it():
    # Fails if: a conflict's day uses the deadline / start date in place of the source date
    es = ents_of(row(3, start_day="2026-11-01"))
    says = lambda d: [{"ref": "O3", "day": d, "text": "返 $200"}, {"ref": "O3", "day": "2026-11-18", "text": "返 $200 返现"}]
    for bad in ("2026-11-30", "2026-11-01"):                        # deadline / start date
        got = NP.check({"plays": [play(["O3"], conflicts=[{"what": "奖励", "says": says(bad)}])], "overview": ""}, es)
        assert got and "day" in got, bad
    assert NP.check({"plays": [play(["O3"], conflicts=[{"what": "奖励", "says": says("2026-11-10")}])], "overview": ""}, es) is None


def test_lone_surrogate_and_bad_history_only_break_one_node(kb, monkeypatch):
    # Fails if: a lone surrogate in model output raises UnicodeEncodeError on write and aborts the round / reading history JSONDecodeError (old text with U+2028) aborts the round
    a, b = two(kb)
    d = good(a, b)
    d["plays"][0]["risks"] = "要签 2 年合约\ud800"
    kb.write_page("telecom/rogers", "页\ud800", "h0", by="codex", raw=d, input_hash="i", now=NOW)
    assert kb.node_rows()["telecom/rogers"]["page"] == "页?"
    c = K.ref(kb.put({"node": "telecom/bell", "merchant": "Bell", "title": "Bell 携号转网送 $50", "reward": "$50", "end_day": "2026-11-30",
                      "regions": ["CA"]}, src("https://forums.redflagdeals.com/bell-1", at=NOW - D / 8), now=NOW)["offer"])
    real = kb.histories

    def bad(ids):
        if any(int(i) == int(c[1:]) for i in ids):
            raise json.JSONDecodeError("Unterminated string", "x", 0)
        return real(ids)
    monkeypatch.setattr(kb, "histories", bad)
    ag, _ = agent(good(a, b))
    out = NP.run(kb, ag, now=NOW, max_n=2, max_tries=2, log=lambda m: None, budget_s=10_000)
    assert out["errors"] == 1 and [x["node"] for x in out["written"]] == ["telecom/rogers"]


def test_fit_pages_leaves_room_for_executor_wrapper_and_usage_card():
    # Fails if: the cap counts only the query result, so the wrapper plus the first usage card still exceeds it and the receipt is truncated wholesale
    from gideon import usagecards as UC
    assert K.TOOL_WRAP_MARGIN >= UC.CARD_MAX + 400
    res = {"nodes": [{"node": "x/y", "summary": "模" * 9000, "summary_by": "model", "code_summary": "代码"}], "offers": []}
    size = len(json.dumps({**res, "nodes": [{"node": "x/y", "summary": "模" * 9000, "summary_by": "model"}]}, ensure_ascii=False))
    got = K.fit_pages(res, size + K.TOOL_WRAP_MARGIN - 1)
    assert got["nodes"][0] == {"node": "x/y", "summary": "代码", "summary_by": "code"}
    res = {"nodes": [{"node": "x/y", "summary": "模" * 9000, "summary_by": "model", "code_summary": "代码"}], "offers": []}
    assert K.fit_pages(res, size + K.TOOL_WRAP_MARGIN)["nodes"][0]["summary_by"] == "model"


def test_kbctl_summarize_rc_counts_skipped(kb, monkeypatch):
    # Fails if: entries change while a named node is generated and nothing is written, yet the command exits 0
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    a, b = two(kb)

    def slow(task):
        kb.put(credit(title="新开户送 $150 话费", reward="$150 话费"), src("https://forums.redflagdeals.com/rogers-150", at=NOW - D / 4),
               now=NOW)
        return good(a, b)
    ag, _ = agent(slow)
    assert KC.main(["summarize", "--node", "telecom/rogers"], kb=kb, now=NOW, out=io.StringIO(), page_agent=ag) == 1
