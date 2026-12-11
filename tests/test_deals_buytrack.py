# -*- coding: utf-8 -*-
"""Deals buy planning · scheduled tracking + background job (docs/design/deals-buy-track.md / deals-buy.md).
Subscription storage, the three capabilities (real executor: replays don't re-run, read-back mismatch = unknown), push
decisions, one scheduler run, background job end to end; sources / model / push are all fakes (no network)."""
from __future__ import annotations

import importlib.util
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.agents.base import AgentResult, Attempt
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.deals import buy as B
from gideon.deals import buytrack as T
from gideon.deals import live as L
from gideon.deals import portals as P

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("deals_buy_job", ROOT / "services" / "deals_kb" / "buy.py")
J = importlib.util.module_from_spec(spec)
spec.loader.exec_module(J)

NOW = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
CFGB = B.load()
TRACK = CFGB.track


def ask(country="CA", spec_="256GB", item="iPhone 17 Pro Max") -> B.Ask:
    return B.Ask(item, "iphone", country, spec_, "不限", ("不限",), True)


def test_add_dedupes_and_validates(tmp_path):
    # Fails if: a second subscription for the same item + country + spec / created without country or iPhone storage /
    # a malformed end date is accepted
    st = T.Store(tmp_path / "t.json")
    s1, new1 = T.add(st, ask(), every="daily", until="", now=NOW, rid="r1", actor="alex", cfg=CFGB)
    s2, new2 = T.add(st, ask(), every="weekly", until="2027-01-31", now=NOW, rid="r2", actor="alex", cfg=CFGB)
    assert new1 and not new2 and s1["id"] == s2["id"] == "T1" and s2["every"] == "weekly" and len(st.load()["subs"]) == 1
    s3, _ = T.add(st, ask(country="US"), every="daily", until="", now=NOW, rid="r3", actor="alex", cfg=CFGB)
    assert s3["id"] == "T2"
    for bad in (dict(a=ask(country="")), dict(a=ask(spec_="")), dict(a=ask(), until="明年")):
        with pytest.raises(T.TrackError):
            T.add(st, bad["a"], every="daily", until=bad.get("until", ""), now=NOW, rid="rx", actor="alex", cfg=CFGB)
    assert "在盯 2 个" in T.answer_list(T.listing(st.load(), NOW), NOW)


def test_cancel_by_id_item_ambiguous_and_replay(tmp_path):
    # Fails if: an item word matching two cancels both / a retry with the same request_id reports not found / no match
    # doesn't list what is being tracked
    st = T.Store(tmp_path / "t.json")
    T.add(st, ask(), every="daily", until="", now=NOW, rid="a", actor="alex", cfg=CFGB)
    T.add(st, ask(country="US"), every="daily", until="", now=NOW, rid="b", actor="alex", cfg=CFGB)
    with pytest.raises(T.TrackError, match="好几个"):
        T.cancel(st, item="iPhone", now=NOW, rid="c")
    assert all(s["status"] == "active" for s in st.load()["subs"])
    done = T.cancel(st, sid="T1", now=NOW, rid="c")
    again = T.cancel(st, sid="T1", now=NOW, rid="c")
    assert done[0]["status"] == "cancelled" and again[0]["id"] == "T1"
    # the owner cancelled after the scheduled run computed but before pushing (re-checked under the lock before push): never push
    assert T.begin_push(st, "T1", "deals-track-T1-1", NOW) is None and T.find(st.load(), "T1").get("pending") is None
    with pytest.raises(T.TrackError, match="T2"):
        T.cancel(st, sid="T9", now=NOW, rid="d")
    assert T.cancel(st, item="iphone 17 pro max", now=NOW, rid="e")[0]["id"] == "T2"


def test_broken_state_is_never_rebuilt(tmp_path):
    # Fails if: a corrupt state file is rebuilt as "no subscriptions" (losing them)
    p = tmp_path / "t.json"
    p.write_text("{坏了", encoding="utf-8")
    with pytest.raises(T.TrackError):
        T.add(T.Store(p), ask(), every="daily", until="", now=NOW, rid="r", actor="alex", cfg=CFGB)
    assert p.read_text(encoding="utf-8") == "{坏了"


@pytest.fixture
def ex(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(T, "state_file", lambda: tmp_path / "buy-track.json")
    reg = CFG.load(ROOT / "config")
    caps = tuple(replace(c, status="enabled", verified=c.verified or "测试") if c.id in B.TRACK_CAPS else c for c in reg.capabilities)
    return Executor(replace(reg, capabilities=caps), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)


def run(ex, cap, params, rid=None):
    out = ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)
    return out.status, (out.receipt.result if out.receipt else None), out


def test_capabilities_readback_and_replay(ex, tmp_path, monkeypatch):
    # Fails if: replaying the same request_id creates another / cancel reports success without read-back / created without
    # country / nothing to cancel counts as success / read-back mismatch reports success
    st, res, _ = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA", "spec": "256GB"}, "r1")
    assert st == "succeeded" and res["ids"] == ["T1"] and "追踪〔T1〕" in res["answer"] and plainout.problem(res["answer"]) is None
    st2, _, out2 = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA", "spec": "256GB"}, "r1")
    assert st2 == "succeeded" and out2.receipt.replayed and len(T.Store().load()["subs"]) == 1
    st3, _, _ = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA"}, "r2")
    assert st3 == "failed" and len(T.Store().load()["subs"]) == 1
    _, lst, _ = run(ex, "deals.tracks", {})
    assert lst["ids"] == ["T1"] and "〔T1〕" in lst["answer"]
    st4, res4, _ = run(ex, "deals.untrack", {"id": "T1"}, "r3")
    assert st4 == "succeeded" and res4["ids"] == ["T1"] and T.find(T.Store().load(), "T1")["status"] == "cancelled"
    st5, _, _ = run(ex, "deals.untrack", {"id": "T1"}, "r4")
    assert st5 == "failed"
    monkeypatch.setattr(T, "add", lambda *a, **k: ({"id": "T9", "label": "x", "every": "daily", "until": ""}, True))
    st6, _, _ = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA", "spec": "512GB"}, "r5")
    assert st6 == "unknown"  # read-back mismatch: never report success


def test_should_push_rules():
    # Fails if: the first run doesn't push (owner doesn't know it's tracking) / pushes when unchanged (spam) / pushes for a
    # few dollars / new tactics don't push / a baseline path with fewer layers is pushed as "more expensive"
    s = {"last": None, "seen_sig": []}
    summ = {"best": {"final": 1800.0}, "sig": ["portal:rakuten2"], "degraded": False}
    assert T.should_push(s, summ, TRACK) == (True, "第一次")
    s = {"last": {"final": 1800.0}, "seen_sig": ["portal:rakuten2"]}
    assert T.should_push(s, summ, TRACK)[0] is False
    assert T.should_push(s, {**summ, "best": {"final": 1795.0}}, TRACK)[0] is False
    assert T.should_push(s, {**summ, "best": {"final": 1770.0}}, TRACK) == (True, "便宜了 30.00")
    assert T.should_push(s, {**summ, "sig": ["portal:rakuten2", "loyalty:pcoptimum"]}, TRACK) == (True, "有新手段")
    assert T.should_push(s, {**summ, "degraded": True, "best": {"final": 1500.0}}, TRACK)[0] is False


def test_finish_run_schedule(tmp_path):
    # Fails if: a successful push doesn't move to the next period (hourly pushes) / failed pushes aren't retried / never
    # computing burns the model every hour
    st = T.Store(tmp_path / "t.json")
    T.add(st, ask(), every="daily", until="", now=NOW, rid="a", actor="alex", cfg=CFGB)
    summ = {"best": {"title": "x", "final": 1800.0, "saved": 1, "pct": 1, "extra": 0}, "sig": ["a"], "degraded": False}
    s = T.finish_run(st, "T1", now=NOW, summ=summ, pushed="succeeded", note="第一次", track_cfg=TRACK)
    assert s["last"]["final"] == 1800.0 and T._ts(s["next_due"]) == NOW + timedelta(days=1) and s["seen_sig"] == ["a"]
    s = T.finish_run(st, "T1", now=NOW, summ=summ, pushed="failed", note="x", track_cfg=TRACK)
    assert T._ts(s["next_due"]) == NOW + timedelta(hours=1)
    for i in range(TRACK["max_fail"]):
        s = T.finish_run(st, "T1", now=NOW, summ=None, pushed="none", note="没算出", track_cfg=TRACK)
    assert T._ts(s["next_due"]) >= NOW + timedelta(hours=20) and s["fails"] == 0


# ---------------------------------------------------------------- fake sources / fake model / fake push

BB_URL = "https://www.bestbuy.ca/api/v2/json/search"


def bb_json(price: float) -> bytes:
    return json.dumps({"products": [
        {"sku": "1", "name": "Apple iPhone 17 Pro Max 256GB - Silver - Unlocked", "regularPrice": 1749.99, "salePrice": price,
         "isMarketplace": False, "productUrl": "/en-ca/product/apple-iphone-17-pro-max-256gb-silver"},
        # Regression: the same search contained carrier instalment listings whose salePrice is monthly (never a list price; the
        # baseline once produced "final $59.36")
        {"sku": "3", "name": "Rogers Apple iPhone 17 Pro Max 256GB - Cosmic Orange - Monthly Financing", "regularPrice": 53.0,
         "salePrice": 53.0, "isMarketplace": False, "productUrl": "/en-ca/product/rogers-apple-iphone-17-pro-max-256gb-monthly"},
        {"sku": "2", "name": "Apple iPhone 16 Pro 128GB", "regularPrice": 999.99, "salePrice": 999.99, "isMarketplace": False,
         "productUrl": "/x"}]}).encode()


class Net:
    def __init__(self, price=1749.99, web=True):
        self.price, self.web, self.urls, self.queries = price, web, [], []

    def fetch(self, url):
        self.urls.append(url)
        if url.startswith(BB_URL):
            return bb_json(self.price)
        raise RuntimeError("假的:没这个页面")

    def search(self, q):
        self.queries.append(q)
        if not self.web:
            raise RuntimeError("限流")
        return {"results": [{"title": "[Shoppers] Best Buy gift card bonus", "url": "https://forums.redflagdeals.com/shoppers-bb-gc-1",
                             "content": "Get 5,000 PC Optimum points for every $50 spent on Best Buy gift cards, limit $500 per transaction"}]}


def deps(net, **kw):
    return {"kb": None, "mkb": None, "raw": kw.get("raw"), "reg": P.load(), "fetch": net.fetch, "search": net.search,
            "load_star": lambda sid: None, "mails": lambda: None, "fetch_portal": lambda url: (_ for _ in ()).throw(RuntimeError("x")),
            "sleep": lambda s: None, "agent_factory": kw.get("agent_factory", lambda d: None)}


def runner(good=True):
    calls = []

    def run_agent(task, chain):
        calls.append((task, chain))
        if not good:
            return AgentResult(ok=False, attempts=[Attempt(chain[0], "rate_limited", "假的限流")])
        p = task.prompt
        n_price = int(re.search(r"〔(\d+)〕\[prices", p).group(1))
        n_web = int(re.search(r"〔(\d+)〕\[web", p).group(1))
        data = {"paths": [{"title": "Shoppers 买 Best Buy 礼品卡再下单", "merchant": "Best Buy 加拿大站", "pay": "giftcard",
                           "layers": [{"kind": "base", "what": "256GB 新机标价", "amount": float(re.search(r"现价 \$([\d,.]+)", p).group(1).replace(",", "")),
                                       "ref": [n_price]},
                                      {"kind": "loyalty", "what": "PC Optimum 每 $50 送 5,000 点", "points": 5000, "per": 50,
                                       "program": "pc-optimum", "cap": 500, "ref": [n_web]}],
                           "steps": [f"先在 Shoppers 买 Best Buy 礼品卡〔{n_web}〕", f"在 Best Buy 用礼品卡下单〔{n_price}〕"],
                           "risks": [f"积分活动是定向的〔{n_web}〕"]}], "unsure": []}
        return AgentResult(ok=True, backend=chain[0], data=data, attempts=[Attempt(chain[0], "ok")])
    run_agent.calls = calls
    return run_agent


class Push:
    def __init__(self, status="succeeded"):
        self.sent, self.status = [], status

    def __call__(self, title, body, rid, *, evidence=""):
        self.sent.append((title, body, rid, evidence))
        return self.status


class Raw:
    def __init__(self):
        self.rows = []

    def add(self, **kw):
        self.rows.append(kw)
        return kw, True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "state_root", lambda: tmp_path / "buy")
    monkeypatch.setattr(B, "log_path", lambda: tmp_path / "buy.log")
    return tmp_path


def factory(rn):
    return lambda deadline: J.make_agent(deadline, run_agent_fn=rn, clock=lambda: NOW, log=lambda m: None)


def test_run_job_end_to_end_with_model(home):
    # Fails if: the DM fails the plain-language gate / final price not computed by code / an iPhone 17 question picks up
    # iPhone 16 prices / the local model isn't the first tier /
    # the record lacks the cheapest path / adopted web material isn't written back for KB ingestion / push request_id lacks
    # the job id
    st, net, push, raw, rn = L.Store(B.state_root()), Net(), Push(), Raw(), runner()
    rec = B.new_record(ask(), actor="alex", now=NOW)
    st.save(rec)
    assert J.run_job(st, rec["job"], deps(net, raw=raw, agent_factory=factory(rn)), push=push, clock=lambda: NOW) == 0
    (title, body, rid, ev), = push.sent
    assert rid == f"deals-buy-{rec['job']}" and ev == f"deals-buy:{rec['job']}" and plainout.problem(body) is None
    assert "$1,909.99" in body.splitlines()[0]  # 1749.99 x 1.12 = 1959.99; $500 x 10% points x 0.1 cents = $50
    assert "iPhone 16" not in body and "小红书(小号还没登录)" in body and "特价邮箱(本地还没存信)" in body
    assert rn.calls[0][1] == ("qwen",)
    r = st.load(rec["job"])
    assert r["status"] == "done" and r["push"] == "succeeded" and r["plan"]["best"]["final"] == 1909.99
    # write-back only covers web material used as a stacking tactic (5 Best Buy list-price pages were once written for extraction)
    assert [(x["source_id"], x["url"]) for x in raw.rows] == [("buy-web", "https://forums.redflagdeals.com/shoppers-bb-gc-1")]


def test_run_job_model_fails_sends_honest_fallback(home):
    # Fails if: all model tiers fail and stacking tactics are invented / doesn't say nothing was summarised / stuck in running
    # without a DM
    st, net, push = L.Store(B.state_root()), Net(), Push()
    rec = B.new_record(ask(), actor="alex", now=NOW)
    st.save(rec)
    assert J.run_job(st, rec["job"], deps(net, agent_factory=factory(runner(good=False))), push=push, clock=lambda: NOW) == 0
    body = push.sent[0][1]
    assert "还没整理出叠加方案" in body.splitlines()[0] and "$1,959.99" in body and plainout.problem(body) is None
    assert st.load(rec["job"])["status"] == "done" and st.load(rec["job"])["plan"]["degraded"] is True


def test_track_due_pushes_first_then_only_on_change_and_stops_after_cancel(home, tmp_path):
    # Fails if: first run doesn't push / pushes unchanged / doesn't push when cheaper / the push body lacks the tracking id
    # and how to cancel (a "取消" (cancel) reply in the thread can't be resolved) / pushes after cancelling /
    # exiting after a push without recording, then pushing again next run
    ts, push = T.Store(tmp_path / "buy-track.json"), Push()
    T.add(ts, ask(), every="daily", until="", now=NOW, rid="a", actor="alex", cfg=CFGB)
    d = deps(Net(), agent_factory=factory(runner()))
    out = J.track_due(ts, d, push=push, clock=lambda: NOW)
    assert out["pushed"] == ["T1"] and "追踪〔T1〕" in push.sent[0][0] and "这是追踪〔T1〕的推送" in push.sent[0][1]
    assert "在这条下面回「取消」" in push.sent[0][1] and push.sent[0][2] == "deals-track-T1-1" and push.sent[0][3] == "deals-track:T1"
    later = NOW + timedelta(days=1, minutes=5)
    out = J.track_due(ts, d, push=push, clock=lambda: later)
    assert out["ran"] == ["T1"] and out["pushed"] == [] and len(push.sent) == 1 and T.find(ts.load(), "T1")["last_note"] == "没变"
    d2 = deps(Net(price=1699.99), agent_factory=factory(runner()))
    out = J.track_due(ts, d2, push=push, clock=lambda: later, force="T1")
    assert out["pushed"] == ["T1"] and "便宜了" in push.sent[-1][0]
    T.cancel(ts, sid="T1", now=later, rid="x")
    assert J.track_due(ts, d2, push=push, clock=lambda: later, force="T1")["ran"] == [] and len(push.sent) == 2
    T.add(ts, ask(country="US", spec_="512GB"), every="daily", until="", now=later, rid="b", actor="alex", cfg=CFGB)
    assert T.begin_push(ts, "T2", "deals-track-T2-1", later)
    out = J.track_due(ts, d2, push=push, clock=lambda: later)
    assert out["stale"] == ["T2"] and T.find(ts.load(), "T2")["last_push"] == "unknown" and len(push.sent) == 2


def test_track_due_expires_and_skips_when_locked(home, tmp_path):
    # Fails if: still tracking after expiry / owner not told it expired / a new run starts while the previous one is unfinished
    import fcntl
    ts, push = T.Store(tmp_path / "buy-track.json"), Push()
    T.add(ts, ask(), every="daily", until="2026-11-30", now=NOW, rid="a", actor="alex", cfg=CFGB)
    with open(tmp_path / "buy-track-run.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        assert J.track_due(ts, deps(Net()), push=push, clock=lambda: NOW)["skipped"] == ["locked"]
    out = J.track_due(ts, deps(Net()), push=push, clock=lambda: NOW)
    assert out["expired"] == ["T1"] and "到期" in push.sent[0][0] and T.find(ts.load(), "T1")["status"] == "expired"


def test_peek_cli_needs_full_conditions(home):
    # Fails if: searching with incomplete conditions (guessing country) / peek pushes or writes records
    out = []
    assert J.main(["peek", "--query", "我最近要买 iPhone 17 Pro Max"], deps=deps(Net()), out=out.append) == 1
    assert J.main(["peek", "--query", "我要买 iPhone 17 Pro Max,在加拿大买,容量 256GB"], deps=deps(Net()), out=out.append) == 0
    assert "$1,959.99" in out[-2] and L.Store(B.state_root()).all() == []


# ---------------------------------------------------------------- new lookups shared by live search and buy (deals mailbox / NAS raw text)

def test_hotmail_search_skips_family_old_and_missing():
    # Fails if: the owner's own work mail (sender is family) is treated as marketing material / mail older than 30 days is
    # included / "nothing stored yet" counts as "checked, nothing found"
    LV = J.LV
    t = NOW.timestamp()
    store = {"mails": [
        {"id": "1", "title": "Best Buy Cyber Monday: iPhone 17 Pro Max deals", "from": "BestBuy.ca", "sent_at": t - 3600, "link": "https://e.bestbuy.ca/v",
         "text": "iPhone 17 Pro Max $1,649.99"},
        {"id": "2", "title": "[acme] PR run failed iPhone build", "from": "Alex Smith", "sent_at": t - 600, "text": "iPhone build"},
        {"id": "3", "title": "Old sale iPhone 17 Pro Max", "from": "Walmart Canada", "sent_at": t - 40 * 86400, "text": "old"}]}
    items, st = LV.hotmail(lambda: store, NOW)
    assert st["status"] == "ok" and [i["title"] for i in items] == ["Best Buy Cyber Monday: iPhone 17 Pro Max deals"]
    assert items[0]["link"] == "https://e.bestbuy.ca/v" and items[0]["source"] == "hotmail"
    assert LV.hotmail(lambda: None, NOW)[1] == {"status": "failed", "why": "本地还没存信"}


class FakeRaw:
    def __init__(self, rows):
        self.rows, self.asked = rows, []

    def recent(self, prefix, since, limit=40):
        self.asked.append(prefix)
        return [r for r in self.rows if r["source_id"].startswith(prefix)]


def test_raw_items_wechat_uses_scrubbed_chat_and_rfd_merges_feed():
    # Fails if: chat material uses the raw body with real member names / the same RFD post appears twice (ingested + feed) /
    # an unreachable DB counts as checked
    LV = J.LV
    raw = FakeRaw([
        {"source_id": "wechat:郑老师VIP群", "url": "wechat:x", "title": "群聊", "body": "张三:Best Buy 礼品卡 Shoppers 20 倍",
         "meta": {"chat": {"group": "郑老师VIP群", "msgs": [{"n": 1, "svr": "9", "who": "群友A", "text": "Best Buy 礼品卡 Shoppers 20 倍",
                                                           "at": "2026-11-30T10:00:00-08:00"}]}}, "posted_at": "2026-11-30T10:00:00-08:00"},
        {"source_id": "rfd-hotdeals", "url": "https://forums.redflagdeals.com/a-1/", "title": "[Best Buy] iPhone 17 Pro Max $100 off",
         "meta": {"entry": {"text": "iPhone 17 Pro Max $100 off at Best Buy"}}, "posted_at": "2026-11-30T10:00:00-08:00"}])
    items, st = LV.raw_items(raw, "wechat", NOW)
    assert st["status"] == "ok" and len(items) == 1 and "张三" not in json.dumps(items, ensure_ascii=False, default=str) and items[0]["link"] == ""
    feed = (b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><id>a</id><title>[Best Buy] iPhone 17 Pro Max $100 off</title>'
            b'<link rel="alternate" href="https://forums.redflagdeals.com/a-1/"/><published>2026-11-30T10:00:00Z</published>'
            b'<content type="html">dup</content></entry><entry><id>b</id><title>Shoppers gift card bonus</title>'
            b'<link rel="alternate" href="https://forums.redflagdeals.com/b-2/"/><published>2026-11-30T11:00:00Z</published>'
            b'<content type="html">5,000 PC Optimum points</content></entry></feed>')
    items, st = LV.raw_items(raw, "rfd", NOW, fetch=lambda u: feed, feed_url="https://forums.redflagdeals.com/feed/forum/9")
    assert [i["link"] for i in items] == ["https://forums.redflagdeals.com/a-1/", "https://forums.redflagdeals.com/b-2/"]
    assert LV.raw_items(None, "rfd", NOW)[1]["status"] == "failed"


def test_write_back_only_web_material_used_as_a_layer():
    # Fails if: pages used only as list prices are written back (a list price isn't a deals tactic) / registry and
    # merchant-price material (not web) is written back /
    # unadopted material is written back / material without a link is written back
    from gideon.deals import buyplan as BP
    ms = [BP.Material(1, "web", "Costco iPhone 17 Pro Max $1,699.99", "Costco $1,699.99", "https://www.costco.ca/x", NOW.isoformat()),
          BP.Material(2, "web", "Shoppers gift card 5,000 points", "5,000 PC Optimum points for every $50", "https://rfd.example/2", NOW.isoformat()),
          BP.Material(3, "registry", "Amex Offers", "spend $1,000 get $100", "https://americanexpress.com/x", "2026-12-01"),
          BP.Material(4, "web", "没被采用的", "x", "https://rfd.example/4", NOW.isoformat()),
          BP.Material(5, "web", "没链接", "y", "", NOW.isoformat())]
    plan = {"paths": [{"refs": [1, 2, 3, 5], "rows": [
        {"kind": "base", "ref": [1]}, {"kind": "loyalty", "ref": [2]}, {"kind": "card_offer", "ref": [3]}, {"kind": "other", "ref": [5]}]}]}
    raw = Raw()
    assert J.write_back(raw, plan, ms, now=NOW, job="j") == 1 and [x["url"] for x in raw.rows] == ["https://rfd.example/2"]
    assert raw.rows[0]["meta"]["entry"]["text"] == "5,000 PC Optimum points for every $50" and raw.rows[0]["fetched_at"] == NOW


def test_connector_params_normalize():
    # Fails if: Elsa putting the spec in the item name ("iPhone 17 Pro Max 256G") creates a second subscription with a
    # different key / channels not split / "加拿大" (Canada) not recognised as a country / created without an item
    from gideon.connectors import deals_buy as CB
    from gideon.core.executor import BeforeEffectError
    a = CB.ask_of({"item": "iPhone 17 Pro Max 256G", "country": "CA", "channels": "官网、Best Buy"}, CFGB)
    assert (a.item, a.spec, a.channels) == ("iPhone 17 Pro Max", "256GB", ("官网", "Best Buy")) and B.key_of(a) == B.key_of(ask())
    assert CB._country("加拿大") == "CA" and CB._country("usa") == "US" and CB._country("火星") == ""
    assert CB.ask_of({"item": "AirPods Pro 3", "country": "US", "budget": "300"}, CFGB).budget == "300 以内"
    with pytest.raises(BeforeEffectError):
        CB.ask_of({"country": "CA"}, CFGB)


# ---------------------------------------------------------------- regression locks from code review

def test_round1_connector_owner_spec_and_until_readback(ex, monkeypatch):
    # Fails if: a family member can list / cancel the owner's tracking / iPhone spec "不限" (any) is accepted / end date not
    # updated but read-back reports success
    out = ex.execute("deals.tracks", {}, principal_kind="feishu", principal_id="ou_sam_test")
    assert out.status != "succeeded"
    from gideon.connectors import deals_buy as CB
    from gideon.core.executor import BeforeEffectError

    class Ctx:
        actor, request_id = "sam", "r"
    with pytest.raises(BeforeEffectError, match="只给 Alex"):
        CB.tracks({}, Ctx())
    with pytest.raises(BeforeEffectError, match="认不出"):
        CB.ask_of({"item": "iPhone 17 Pro Max", "country": "CA", "spec": "不限"}, CFGB)
    st, res, _ = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA", "spec": "256GB", "until": "2027-01-31"}, "u1")
    assert st == "succeeded"
    real_add = T.add
    monkeypatch.setattr(T, "add", lambda st_, a, **k: real_add(st_, a, **{**k, "until": ""}))  # end date not written
    st2, _, _ = run(ex, "deals.track", {"item": "iPhone 17 Pro Max", "country": "CA", "spec": "256GB", "until": "2027-02-28"}, "u2")
    assert st2 == "unknown"


def test_round1_store_pending_frequency_threshold_and_rejected(tmp_path):
    # Fails if: recovering a pushed-but-unrecorded run doesn't record that plan and reuses the old request_id (same change
    # pushed again) / weekly -> daily still waits a week / a drop exactly at the 1% threshold is missed /
    # a rejected push is treated as unchanged and moved to the next period
    st = T.Store(tmp_path / "t.json")
    T.add(st, ask(), every="weekly", until="", now=NOW, rid="a", actor="alex", cfg=CFGB)
    T.finish_run(st, "T1", now=NOW, summ={"best": {"final": 1800.0, "title": "x", "saved": 0, "pct": 0, "extra": 0}, "sig": ["a"]},
                 pushed="succeeded", note="", track_cfg=TRACK)
    assert T._ts(T.find(st.load(), "T1")["next_due"]) == NOW + timedelta(days=7)
    T.add(st, ask(), every="daily", until="", now=NOW + timedelta(hours=1), rid="b", actor="alex", cfg=CFGB)
    assert T._ts(T.find(st.load(), "T1")["next_due"]) == NOW + timedelta(hours=1)
    summ = {"best": {"final": 1700.0, "title": "y", "saved": 0, "pct": 0, "extra": 0}, "sig": ["a", "b"]}
    T.begin_push(st, "T1", "deals-track-T1-2", NOW, summ)
    assert T.stale_pending(st, NOW) == ["T1"]
    s = T.find(st.load(), "T1")
    assert s["last"]["final"] == 1700.0 and s["runs"] == 2 and "b" in s["seen_sig"]
    assert T.should_push({"last": {"final": 1001.0}, "seen_sig": []}, {"best": {"final": 990.99}, "sig": []},
                         {"drop_abs": 0, "drop_pct": 0.01})[0] is True
    s = T.finish_run(st, "T1", now=NOW, summ=summ, pushed="rejected", note="", track_cfg=TRACK)
    assert T._ts(s["next_due"]) == NOW + timedelta(hours=1)


def test_round1_prices_exact_model_and_portals_per_domain():
    # Fails if: a 17 Pro Max question picks up 17 Pro / a phone case becomes the list price / the portal comparison only
    # checked two portals but reports all 4 read
    a = ask()
    assert J.same_model("Apple iPhone 17 Pro Max 256GB - Silver - Unlocked", a)
    assert not J.same_model("Apple iPhone 17 Pro 256GB - Silver", a)
    assert not J.same_model("OtterBox Case for iPhone 17 Pro Max", a)
    assert not J.same_model("Apple iPhone 17 Pro Max 256GB", B.Ask("iPhone 17 Pro", "iphone", "CA", "256GB"))
    calls = []

    def fake_compare(q, reg, **kw):
        calls.append(q)
        upto = q.endswith(".ca") and q.startswith("best")
        return {"targets": [{"name": q, "domain": q, "rows": [{"state": "ok", "name": "Rakuten.ca", "pct": 3.0, "base_pct": 1.0,
                                                               "upto": upto, "cats_top": ["电脑"], "pays": "cash", "url": f"https://r/{q}"}]}]}
    m = J.Mats()
    orig = J.P.compare
    J.P.compare = fake_compare
    try:
        st = J.g_portals(a, CFGB, m, reg=None, now=NOW)
    finally:
        J.P.compare = orig
    assert calls == list(CFGB.product("iphone").merchants["CA"]) and st["status"] == "ok"
    # main rate "up to 3%": no generic rate (never use the lowest category tier as generic); not "up to": generic = main rate
    assert "没写通用费率" in m.items[0].text and "最高 3%" in m.items[0].text and m.items[0].data["general"] is None
    assert "通用返 3%" in m.items[1].text and m.items[1].data["general"] == 3.0


def test_round1_private_sources_scrubbed_before_model():
    # Fails if: emails / phone numbers from deals-mailbox / group / chat material reach the cloud prompt verbatim
    m = J.Mats()
    w = J.words_of(ask(), CFGB)
    J._add_leads([{"title": "iPhone 17 Pro Max deal for alex@example.com", "text": "Call 604-555-1234, iPhone 17 Pro Max $1,599",
                   "link": "", "published": None}], "hotmail", w, m, 3)
    assert "alex@example.com" not in m.items[0].title and "604-555-1234" not in m.items[0].text and "$1,599" in m.items[0].text


def test_round1_raw_items_window_and_feed_without_db():
    # Fails if: an old message quoted inside a chat chunk counts as recent material / an unreachable DB also skips RFD hot
    # threads / a failed hot-thread read still counts as complete
    LV = J.LV
    raw = FakeRaw([{"source_id": "wechat:群", "url": "", "title": "", "meta": {"chat": {"group": "群", "msgs": [
        {"n": 1, "svr": "1", "text": "老的 Best Buy 礼品卡", "at": "2026-08-01T10:00:00-07:00"},
        {"n": 2, "svr": "2", "text": "新的 Best Buy 礼品卡", "at": "2026-11-30T10:00:00-08:00"}]}}, "posted_at": "2026-11-30T10:00:00-08:00"}])
    items, _ = LV.raw_items(raw, "wechat", NOW)
    assert [i["text"] for i in items] == ["新的 Best Buy 礼品卡"]
    feed = (b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><id>b</id><title>Best Buy gift card</title>'
            b'<link rel="alternate" href="https://forums.redflagdeals.com/b-2/"/><published>2026-11-30T11:00:00Z</published>'
            b'<content type="html">x</content></entry></feed>')
    items, st = LV.raw_items(None, "rfd", NOW, fetch=lambda u: feed, feed_url="https://forums.redflagdeals.com/feed/forum/9")
    assert st["status"] == "ok" and len(items) == 1
    _, st = LV.raw_items(FakeRaw([]), "rfd", NOW, fetch=lambda u: (_ for _ in ()).throw(RuntimeError("x")), feed_url="https://f")
    assert st["status"] == "ok" and st.get("why")


def test_round2_sensitive_mail_skipped_and_codes_scrubbed():
    # Fails if: verification-code / order-confirmation mail counts as marketing material / standalone long numbers in the
    # body (codes, order numbers) reach the cloud prompt
    LV = J.LV
    t = NOW.timestamp()
    store = {"mails": [
        {"id": "1", "title": "Your order #123456 has shipped", "from": "Best Buy", "sent_at": t - 60, "text": "iPhone 17 Pro Max"},
        {"id": "2", "title": "Your verification code", "from": "Amazon.ca", "sent_at": t - 60, "text": "code 482913 for iPhone 17 Pro Max"},
        {"id": "3", "title": "iPhone 17 Pro Max deals", "from": "Best Buy", "sent_at": t - 60, "text": "iPhone 17 Pro Max $1,649.99 ref 9934871"}]}
    items, _ = LV.hotmail(lambda: store, NOW)
    assert [i["title"] for i in items] == ["iPhone 17 Pro Max deals"]
    m = J.Mats()
    J._add_leads(items, "hotmail", J.words_of(ask(), CFGB), m, 3)
    assert "9934871" not in m.items[0].text and "$1,649.99" in m.items[0].text
