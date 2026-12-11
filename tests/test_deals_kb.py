# -*- coding: utf-8 -*-
"""Deals knowledge base: offer store -- merge/dedup / newer sources override with history / status derivation / daily sweep / re-derive on read / catalog-scoped queries / ops entry point.
The DB is the throwaway PG from tests/pgtmp.py (connected as gideon_rw, grants checked too); the clock is injected; no real DB, no network."""
from __future__ import annotations

import importlib.util
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon.connectors import deals as CD
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store
from gideon.deals import catalog as C
from gideon.deals import kb as K
from gideon.dev import backlogdb as BD
from gideon.timeutil import home_tz

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)        # daytime 11-20 local
D = timedelta(days=1)
spec = importlib.util.spec_from_file_location("deals_kbctl", ROOT / "services" / "deals_kb" / "kbctl.py")
KC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(KC)


@pytest.fixture
def kb(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return K.KB(c.pg("gideon_rw", name))


def offer(**kw):
    o = {"node": "telecom/rogers", "merchant": "Rogers", "title": "携号转网送 iPhone 16 月供减 $20", "reward": "月供减 $20",
         "conditions": "2 年合约", "end_day": "2026-11-30", "regions": ["CA"]}
    o.update(kw)
    return o


def src(url="https://forums.redflagdeals.com/rogers-iphone-1", at=NOW - 2 * D, **kw):
    return {"url": url, "kind": "forum", "title": "Rogers iPhone 16 deal", "posted_at": at.isoformat(), **kw}


# ---------------------------------------------------------------- put / merge

def test_put_creates_offer_with_source_history_and_node_summary(kb):
    # Fails if: a new entry records no source / history, status not derived from the deadline, node summary not rewritten
    r = kb.put(offer(), src(), now=NOW)
    o = r["offer"]
    assert r["outcome"] == "created" and o["status"] == "active" and o["end_day"] == "2026-11-30"
    assert [s["url"] for s in kb.sources([o["id"]])] == ["https://forums.redflagdeals.com/rogers-iphone-1"]
    h = kb.history(o["id"])
    assert [x["event"] for x in h] == ["created"] and h[0]["after"]["reward"] == "月供减 $20"
    assert o["field_src"]["reward"] == "https://forums.redflagdeals.com/rogers-iphone-1"
    node = kb.node_rows()["telecom/rogers"]
    assert node["active_n"] == 1 and f"〔O{o['id']}〕" in node["summary"] and "截止 11月30日" in node["summary"]


def test_same_source_again_changes_nothing(kb):
    # Fails if: re-scanning the same source adds a history row / an extra source row (dedup broken)
    first = kb.put(offer(), src(), now=NOW)["offer"]
    r = kb.put(offer(), src(), now=NOW + D)
    assert r["outcome"] == "same" and r["offer"]["id"] == first["id"]
    assert len(kb.sources([first["id"]])) == 1 and len(kb.history(first["id"])) == 1
    assert len(kb.offers()) == 1


def test_newer_source_overwrites_with_history_older_only_fills_blanks(kb):
    # Fails if: a newer source does not override (stale reward stays) / override keeps no history / an older source overrides a newer one
    o1 = kb.put(offer(conditions=""), src(at=NOW - 10 * D), now=NOW)["offer"]
    r = kb.put(offer(reward="月供减 $30", end_day="2026-12-05", conditions=""),
               src(url="https://www.rogers.com/iphone-offer", kind="official", at=NOW - 5 * D), now=NOW)
    o2 = r["offer"]
    assert r["outcome"] == "updated" and o2["id"] == o1["id"]
    assert o2["reward"] == "月供减 $30" and o2["end_day"] == "2026-12-05" and o2["credibility"] == 5
    assert o2["field_src"]["reward"] == "https://www.rogers.com/iphone-offer"
    upd = [h for h in kb.history(o1["id"]) if h["event"] == "updated"][0]
    assert upd["before"]["reward"] == "月供减 $20" and upd["after"]["reward"] == "月供减 $30"
    o3 = kb.put(offer(reward="月供减 $10", conditions="只限新号", end_day="2026-11-25"),
                src(url="https://old.example.com/post", at=NOW - 20 * D), now=NOW)["offer"]
    assert o3["reward"] == "月供减 $30" and o3["end_day"] == "2026-12-05"       # older sources do not override
    assert o3["conditions"] == "只限新号"                                          # only fill empty fields
    assert len(kb.sources([o1["id"]])) == 3


def test_not_found_never_overwrites_known_steps(kb):
    # Fails if: a later extraction writing "not found" for a step wipes an already-verified step
    o = kb.put(offer(steps={"apply": "官网 Switch 页面下单"}), src(at=NOW - 5 * D), now=NOW)["offer"]
    o = kb.put(offer(steps={"apply": K.NOT_FOUND, "payout": "次月账单抵扣"}), src(url="https://x.example/2", at=NOW - D), now=NOW)["offer"]
    assert o["steps"] == {"apply": "官网 Switch 页面下单", "payout": "次月账单抵扣"}


def test_no_deadline_is_unverified_then_stale_after_category_days(kb):
    # Fails if: no deadline counts as active / past the category's max age (telecom 30 days) still active / no status history
    o = kb.put(offer(end_day=None, title="Rogers 老用户送 50GB"), src(at=NOW - 40 * D), now=NOW - 39 * D)["offer"]
    assert o["status"] == "unverified" and o["status_reason"] == "没写截止日期"
    r = kb.sweep(now=NOW)
    assert [x["ref"] for x in r["stale"]] == [f"O{o['id']}"] and r["expired"] == []
    got = kb.offer(o["id"])
    assert got["status"] == "stale" and "30 天没有新来源佐证" in got["status_reason"]
    assert kb.history(o["id"])[-1]["event"] == "status"
    # corroborated by a new source -> back to unverified (stale is not permanent)
    back = kb.put(offer(end_day=None, title="Rogers 老用户送 50GB"), src(url="https://x.example/new", at=NOW - D), now=NOW)["offer"]
    assert back["status"] == "unverified"


def test_sweep_marks_expired_and_search_does_not_offer_it(kb):
    # acceptance replay: a past-deadline offer -> scheduled task marks expired -> asking about Rogers iPhone does not present it as valid and says it expired;
    # valid ones come with deadline + source link
    old = kb.put(offer(title="黑五 iPhone 15 半价", reward="半价", end_day="2026-11-15"),
                 src(url="https://forums.redflagdeals.com/rogers-bf"), now=NOW - 12 * D)["offer"]
    good = kb.put(offer(), src(), now=NOW - D)["offer"]
    assert kb.offer(old["id"])["status"] == "active"                  # not yet expired at ingest time
    r = kb.sweep(now=NOW)
    assert [x["ref"] for x in r["expired"]] == [f"O{old['id']}"] and "telecom/rogers" in r["nodes"]
    assert kb.offer(old["id"])["status"] == "expired" and kb.offer(old["id"])["status_reason"] == "截止日 11月15日 已过"
    res = CD.search({"query": "Rogers 有什么 iPhone offer"}, None, kb=kb, now=NOW)
    assert res["routed"] == "index" and [n["node"] for n in res["nodes"]] == ["telecom/rogers"]
    assert [v["ref"] for v in res["offers"]] == [f"O{good['id']}"]
    assert [(v["ref"], v["status"]) for v in res["inactive"]] == [(f"O{old['id']}", "expired")]
    ans = res["answer"]
    assert f"〔O{good['id']}〕" in ans and "截止 11月30日" in ans and "https://forums.redflagdeals.com/rogers-iphone-1" in ans
    old_line = next(ln for ln in ans.splitlines() if f"〔O{old['id']}〕" in ln)
    assert "已过期" in old_line and "https://forums.redflagdeals.com/rogers-bf" not in ans
    assert "已过期" in kb.node_rows()["telecom/rogers"]["summary"]


def test_read_time_rejudge_without_sweep(kb):
    # Fails if: the read side trusts only the stored status -> on a day the sweep did not run, past-deadline offers are shown to Elsa as valid
    o = kb.put(offer(end_day="2026-11-18"), src(), now=NOW - 5 * D)["offer"]
    assert kb.offer(o["id"])["status"] == "active"
    res = kb.search(node="telecom/rogers", now=NOW)
    assert res["offers"] == [] and res["inactive"][0]["status"] == "expired"
    assert kb.offer(o["id"])["status"] == "active"                       # search is read-only
    # still valid on the deadline day (household timezone)
    assert kb.search(node="telecom/rogers", now=datetime(2026, 11, 18, 23, 59, tzinfo=home_tz()))["offers"]


def test_source_saying_dead_expires_but_negation_does_not(kb):
    # Fails if: a source saying dead / expired is not flagged; or "not dead yet" (or its Chinese form) is flagged as expired
    o = kb.put(offer(), src(at=NOW - 3 * D), now=NOW)["offer"]
    o = kb.put(offer(), src(url="https://forums.redflagdeals.com/rogers-iphone-1?page=3", at=NOW - D,
                            excerpt="Update: this deal is DEAD as of today"), now=NOW)["offer"]
    assert o["status"] == "expired" and "来源说已结束" in o["status_reason"]
    p = kb.put(offer(title="Bell 送 $100 礼卡", node="telecom/bell", merchant="Bell"),
               src(url="https://x.example/bell", excerpt="not dead yet, 还没失效,刚办成"), now=NOW)["offer"]
    assert p["status"] == "active"
    q = kb.put(offer(title="Telus 送耳机", node="telecom/telus", merchant="Telus", end_day=None),
               src(url="https://x.example/telus", excerpt="YMMV,有人说不一定成"), now=NOW)["offer"]
    assert q["status"] == "unverified" and q["flags"] == ["ymmv"]          # YMMV is annotation only


def test_live_source_after_dead_report_revives(kb):
    # Fails if: after one dead report, an official extension with a newer valid source still leaves it expired (newer sources override)
    kb.put(offer(), src(at=NOW - 5 * D), now=NOW)
    kb.put(offer(), src(url="https://x.example/dead", at=NOW - 4 * D, excerpt="已失效"), now=NOW)
    o = kb.put(offer(end_day="2026-12-31"), src(url="https://www.rogers.com/extended", at=NOW - D), now=NOW)["offer"]
    assert o["status"] == "active" and o["end_day"] == "2026-12-31"


def test_supersede_and_detail(kb):
    # Fails if: superseded offers are still shown as valid / missing steps in drill-down not marked "not found"
    a = kb.put(offer(), src(), now=NOW)["offer"]
    b = kb.put(offer(title="携号转网送 iPhone 17", reward="月供减 $25", steps={"apply": "门店办理"}),
               src(url="https://x.example/17"), now=NOW)["offer"]
    kb.supersede(a["id"], b["id"], now=NOW)
    kb.supersede(a["id"], b["id"], now=NOW)                                # rerun does not error (already marked)
    res = kb.search(node="telecom/rogers", now=NOW)
    assert [v["ref"] for v in res["offers"]] == [f"O{b['id']}"] and res["inactive"][0]["status"] == "superseded"
    det = kb.search(offer=f"O{b['id']}", now=NOW)["detail"]
    assert det["steps"]["apply"]["text"] == "门店办理" and det["steps"]["payout"]["text"] == K.NOT_FOUND
    assert det["steps"]["apply"]["from"] == "https://x.example/17" and det["history_n"] == 1


def test_routing_is_index_first(kb):
    # Fails if: searches the whole DB when no node matched / unknown node not rejected
    kb.put(offer(), src(), now=NOW)
    none = kb.search(query="明天天气怎么样", now=NOW)
    assert none["routed"] == "none" and none["offers"] == [] and any(x["node"] == "telecom/rogers" and x["active"] == 1
                                                                     for x in none["index"])
    with pytest.raises(K.KBError):
        kb.search(node="telecom/nope", now=NOW)
    cat = kb.search(node="telecom", now=NOW)
    assert cat["routed"] == "category" and [n["node"] for n in cat["nodes"]] == ["telecom/rogers"]


def test_version_conflict_rereads_and_merges(kb, monkeypatch):
    # Fails if: a concurrent write (sweep just bumped the version) is overwritten or errors, losing the other side's change
    o = kb.put(offer(), src(at=NOW - 3 * D), now=NOW)["offer"]
    real, bumped = kb.sources, []

    def racing(ids):
        if not bumped:
            bumped.append(1)
            kb.pg.run(f"UPDATE gideon.deals_offer SET version = version + 1, conditions = '并发写入', "
                      f"steps = '{{\"caveats\": \"并发写入\"}}'::jsonb WHERE id = {o['id']};")
        return real(ids)
    monkeypatch.setattr(kb, "sources", racing)
    got = kb.put(offer(reward="月供减 $30", conditions="", steps={"payout": "次月抵扣"}), src(url="https://x.example/new", at=NOW - D),
                 now=NOW)["offer"]
    assert got["reward"] == "月供减 $30" and got["conditions"] == "并发写入" and bumped
    assert got["steps"] == {"caveats": "并发写入", "payout": "次月抵扣"}        # steps merged against a stale version must not overwrite the concurrent write


def test_readback_mismatch_is_unknown(kb, monkeypatch):
    # Fails if: success reported when the source cannot be read back after the write (outcome unknown, but caller thinks it is written)
    real = kb.sources
    monkeypatch.setattr(kb, "sources", lambda ids: [] if len(kb.history(ids[0]) if ids else []) else real(ids))
    with pytest.raises(K.UnknownWrite):
        kb.put(offer(), src(), now=NOW)


# ---------------------------------------------------------------- input / catalog

def test_clean_offer_rejects_bad_input():
    # Fails if: unknown node / deadline before start / bad regions / bad step keys still stored
    cat = C.load()
    for bad in (offer(node="telecom/nope"), offer(title=""), offer(start_day="2026-12-01"), offer(regions=["CN"]),
                offer(steps={"how": "x"}), offer(end_day="11/30"), offer(reward_cad="abc")):
        with pytest.raises(K.KBError):
            K.clean_offer(bad, cat)
    assert K.clean_offer(offer(), cat)["key"] == "telecom/rogers|rogers|携号转网送iphone16月供减20"
    with pytest.raises(K.KBError):
        K.clean_source({"url": " "})


def test_says_ended_words_and_negation():
    # Fails if: "dead" in deadline, "ended" in extended, "not dead" (or its Chinese form) treated as ended
    for t in ("This deal is dead", "[Expired] Rogers", "活动已结束", "已失效", "被砍了", "no longer available"):
        assert K.says_ended(t), t
    for t in ("deadline is Nov 30", "offer extended to Dec", "not dead yet", "还没失效", "没有结束", "recommended"):
        assert not K.says_ended(t), t


def test_catalog_validation_and_routing(tmp_path):
    # Fails if: catalog lacks other / invalid node id still loads; merchant + category word routed wrong; everyday questions treated as deals questions
    cat = C.load()
    assert [n.id for n in cat.route("Rogers 有什么 iPhone offer")] == ["telecom/rogers"]
    assert [n.id for n in cat.route("TD 开卡奖励")] == ["card-bonus/td"]
    assert {n.id for n in cat.route("TD 有什么 offer")} == {"card-bonus/td", "bank-bonus/td"}
    assert all(n.category == "bank-bonus" for n in cat.route("银行开户奖励"))
    for q in ("Rogers 有什么 iPhone offer", "Amex 开卡", "Rogers 手机套餐", "有没有银行开户奖励", "最近有什么撸毛"):
        assert cat.is_deals_question(q), q
    for q in ("下周旅行的酒店订好了吗", "rogers 账单怎么这么贵", "Mia 得了什么奖励", "明天 library day 吗", "Bell 的电话多少"):
        assert not cat.is_deals_question(q), q
    bad = tmp_path / "c.toml"
    bad.write_text('[gate]\nkeywords = ["x"]\n[[category]]\nid = "a"\ntitle = "A"\nstale_days = 3\naliases = ["a"]\n'
                   '[[category.node]]\nid = "b"\ntitle = "B"\naliases = ["b"]\n')
    with pytest.raises(C.CatalogError):
        C.load(bad)
    bad.write_text(bad.read_text().replace('id = "b"', 'id = "B_x"'))
    with pytest.raises(C.CatalogError):
        C.load(bad)


# ---------------------------------------------------------------- capability / ops entry

def test_capability_via_executor(kb, tmp_path, monkeypatch):
    # Fails if: capability bypasses the executor / unknown node not reported failed / DB unreachable raises into the chat
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    kb.put(offer(), src(), now=NOW)
    ex = Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    out = ex.execute("deals.search", {"query": "Rogers iPhone"}, principal_kind="cli", principal_id="alex")
    assert out.status == "succeeded" and "截止 11月30日" in out.receipt.result["answer"]
    assert ex.execute("deals.search", {"node": "telecom/nope"}, principal_kind="cli", principal_id="alex").status == "failed"
    monkeypatch.setattr(K, "default_kb", lambda: None)
    with pytest.raises(BeforeEffectError):
        CD.search({}, None)

    class Down:
        def search(self, **kw):
            raise BD.Unreachable("ssh 连不上")
    with pytest.raises(BeforeEffectError):
        CD.search({}, None, kb=Down())


def test_kbctl_add_show_sweep(kb, tmp_path, monkeypatch, capsys):
    # Fails if: ops add does not merge / supersedes ignored / sweep --dry-run writes / bad input exits 0
    f = tmp_path / "o.json"
    f.write_text(json.dumps({"offer": offer(end_day="2026-11-15"), "source": src()}, ensure_ascii=False))
    out = io.StringIO()
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW - 10 * D, out=out) == 0
    ref = json.loads(out.getvalue())["ref"]
    f.write_text(json.dumps({"offer": offer(title="新版"), "source": src(url="https://x.example/v2"), "supersedes": [ref]},
                            ensure_ascii=False))
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW - 9 * D, out=io.StringIO()) == 0
    assert kb.offer(int(ref[1:]))["status"] == "superseded"
    f.write_text(json.dumps({"offer": offer(end_day="2026-11-16", title="会过期"), "source": src(url="https://x.example/v3")},
                            ensure_ascii=False))
    KC.main(["add", "--json", str(f)], kb=kb, now=NOW - 9 * D, out=io.StringIO())
    dry = io.StringIO()
    assert KC.main(["sweep", "--dry-run"], kb=kb, now=NOW, out=dry) == 0
    assert len(json.loads(dry.getvalue())["expired"]) == 1 and all(o["status"] != "expired" for o in kb.offers())
    assert KC.main(["sweep"], kb=kb, now=NOW, out=io.StringIO()) == 0
    assert sum(o["status"] == "expired" for o in kb.offers()) == 1
    shown = io.StringIO()
    assert KC.main(["show", ref], kb=kb, now=NOW, out=shown) == 0 and json.loads(shown.getvalue())["offer"]["status"] == "superseded"
    f.write_text(json.dumps({"offer": offer(node="x/y"), "source": src()}))
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=io.StringIO()) == 1
    assert "sweep dry=False" in KC.log_path().read_text(encoding="utf-8")


def test_sweep_service_registered_on_server():
    # Fails if: scheduled task deals-kb-sweep not registered / not on server / command is not kbctl.py sweep (nobody marks expiry)
    from gideon.dev import deploy as DP
    sv = next(x for x in DP.load_services(ROOT) if x.id == "deals-kb-sweep")
    assert sv.host == "server" and sv.kind == "cron" and sv.command.endswith("services/deals_kb/kbctl.py sweep")
    assert (ROOT / "services" / "deals_kb" / "kbctl.py").is_file()


# ---------------------------------------------------------------- review regressions (1)

def test_same_url_older_recrawl_does_not_revive(kb):
    # Fails if: an older fetch of the same link (not saying dead) arrives later and overwrites the newer "expired" record, reviving the offer
    u = "https://forums.redflagdeals.com/rogers-iphone-1"
    kb.put(offer(), src(url=u, at=NOW - 3 * D, fetched_at=(NOW - 3 * D).isoformat()), now=NOW)
    o = kb.put(offer(), {"url": u, "kind": "forum", "posted_at": (NOW - 3 * D).isoformat(), "fetched_at": (NOW - D).isoformat(),
                         "excerpt": "dead now"}, now=NOW)["offer"]
    assert o["status"] == "expired"
    o = kb.put(offer(), {"url": u, "kind": "forum", "posted_at": (NOW - 3 * D).isoformat(), "fetched_at": (NOW - 2 * D).isoformat(),
                         "excerpt": "works"}, now=NOW)["offer"]
    assert o["status"] == "expired" and [x["says_ended"] for x in kb.sources([o["id"]])] == [True]


def test_newer_confirmation_advances_fields_time(kb):
    # Fails if: a newer source confirming the reward (unchanged) does not advance fields_at -> a stale source in between reverts the reward
    kb.put(offer(reward="月供减 $20"), src(url="https://x.example/a", at=NOW - 10 * D), now=NOW)
    kb.put(offer(reward="月供减 $20"), src(url="https://x.example/b", at=NOW - 2 * D), now=NOW)
    o = kb.put(offer(reward="月供减 $10"), src(url="https://x.example/c", at=NOW - 5 * D), now=NOW)["offer"]
    assert o["reward"] == "月供减 $20"


def test_search_summary_is_rejudged_at_read_time(kb):
    # Fails if: search returns the stored node summary directly -- when the sweep has not run, the summary still calls past-deadline offers valid
    o = kb.put(offer(end_day="2026-11-18"), src(), now=NOW - 5 * D)["offer"]
    assert "截止 11月18日" in kb.node_rows()["telecom/rogers"]["summary"]
    summ = kb.search(node="telecom/rogers", now=NOW)["nodes"][0]["summary"]
    assert "有效 0 条" in summ and f"〔O{o['id']}〕" in summ and "已过期" in summ


def test_refresh_node_rewrites_when_items_change_underneath(kb, monkeypatch):
    # Fails if: entries change concurrently during summary refresh and a summary from the stale snapshot overwrites the new one and sticks
    kb.put(offer(), src(), now=NOW)
    b = kb.put(offer(title="Rogers 老用户送 50GB", end_day="2026-12-20"), src(url="https://x.example/b"), now=NOW)["offer"]
    real, n = kb.node_view, []

    def stale_first(node, now):
        v, i = real(node, now=now)
        n.append(1)
        return ([o for o in v if o["id"] != b["id"]], i) if len(n) == 1 else (v, i)
    kb.pg.run("UPDATE gideon.deals_node SET items_hash = 'x';")
    monkeypatch.setattr(kb, "node_view", stale_first)
    assert kb.refresh_node("telecom/rogers", now=NOW)
    assert f"〔O{b['id']}〕" in kb.node_rows()["telecom/rogers"]["summary"] and len(n) >= 3


def test_kbctl_supersede_checks_first_and_reports_failure(kb, monkeypatch, tmp_path):
    # Fails if: a bad supersedes id is reported only after writing the new entry; supersede not marked (version conflict) still reports success; no DB reply is not reported as unknown outcome
    f = tmp_path / "o.json"
    f.write_text(json.dumps({"offer": offer(), "source": src(), "supersedes": ["O999"]}, ensure_ascii=False))
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=io.StringIO()) == 1 and kb.offers() == []
    a = kb.put(offer(title="旧"), src(url="https://x.example/old"), now=NOW)["offer"]
    monkeypatch.setattr(kb, "set_status", lambda *x, **k: False)
    f.write_text(json.dumps({"offer": offer(), "source": src(), "supersedes": [f"O{a['id']}"]}, ensure_ascii=False))
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=io.StringIO()) == 1
    assert kb.offer(a["id"])["status"] == "active"

    class Lost:
        def sweep(self, **kw):
            raise BD.UnknownOutcome("psql 超过 20s 没返回")
    err = io.StringIO()
    monkeypatch.setattr(KC.sys, "stderr", err)
    assert KC.main(["sweep"], kb=Lost(), now=NOW, out=io.StringIO()) == 1 and "outcome unknown" in err.getvalue()


# ---------------------------------------------------------------- review regressions (2)

def test_same_url_older_crawl_only_fills_blanks(kb):
    # Fails if: a late older fetch of the same link merges fields before ordering -> overwrites the reward from the newer fetch
    u = "https://x.example/thread"
    kb.put(offer(reward="月供减 $30", conditions=""), {"url": u, "posted_at": (NOW - 9 * D).isoformat(), "fetched_at": (NOW - D).isoformat()}, now=NOW)
    o = kb.put(offer(reward="月供减 $10", conditions="只限新号"),
               {"url": u, "posted_at": (NOW - 9 * D).isoformat(), "fetched_at": (NOW - 2 * D).isoformat()}, now=NOW)["offer"]
    assert o["reward"] == "月供减 $30" and o["conditions"] == "只限新号"


def test_field_times_are_per_field(kb):
    # Fails if: all fields share one timestamp -- a new source without a reward advances the reward time, blocking a later real reward update
    kb.put(offer(reward="月供减 $20", conditions=""), src(url="https://x.example/a", at=NOW - 10 * D), now=NOW)
    kb.put(offer(reward="", conditions="2 年合约"), src(url="https://x.example/b", at=NOW - 2 * D), now=NOW)
    o = kb.put(offer(reward="月供减 $25", conditions="1 年合约"), src(url="https://x.example/c", at=NOW - 5 * D), now=NOW)["offer"]
    assert o["reward"] == "月供减 $25" and o["conditions"] == "2 年合约"
    assert o["field_at"]["reward"].startswith((NOW - 5 * D).date().isoformat()) and o["field_src"]["reward"] == "https://x.example/c"


def test_recrawl_without_posted_time_keeps_order(kb):
    # Fails if: a refetch without post time orders by fetch time (DB still has the old post time) -> suppresses another source's "ended" and revives it
    u = "https://x.example/orig"
    kb.put(offer(), {"url": u, "posted_at": (NOW - 5 * D).isoformat(), "fetched_at": (NOW - 5 * D).isoformat()}, now=NOW)
    kb.put(offer(), src(url="https://x.example/dead", at=NOW - 3 * D, excerpt="已失效"), now=NOW)
    o = kb.put(offer(), {"url": u, "fetched_at": NOW.isoformat(), "excerpt": "还能办"}, now=NOW)["offer"]
    assert o["status"] == "expired"


def test_readback_failure_after_write_is_unknown_and_node_refresh_is_not_fatal(kb, monkeypatch):
    # Fails if: read-back connection failure after the write raises a plain DB error (caller re-runs as unwritten); a failed node-summary refresh reports a completed put as failed
    real = kb.offer
    calls = []

    def flaky(oid):
        calls.append(oid)
        if len(calls) == 1:
            raise BD.Unreachable("ssh 断了")
        return real(oid)
    monkeypatch.setattr(kb, "offer", flaky)
    with pytest.raises(K.UnknownWrite):
        kb.put(offer(), src(), now=NOW)
    assert len(kb.offers()) == 1                                           # it was actually written
    monkeypatch.setattr(kb, "offer", real)

    def boom(*a, **k):
        raise BD.Unreachable("ssh 断了")
    monkeypatch.setattr(kb, "refresh_node", boom)
    assert kb.put(offer(title="另一条"), src(url="https://x.example/z"), now=NOW)["outcome"] == "created"


def test_kbctl_log_failure_does_not_hide_written_offer(kb, monkeypatch, tmp_path):
    # Fails if: a log-write failure after the put (disk full / no permission) exits 1 as "invalid input", hiding that it was written
    f = tmp_path / "o.json"
    f.write_text(json.dumps({"offer": offer(), "source": src()}, ensure_ascii=False))
    (tmp_path / "afile").write_text("x")
    monkeypatch.setattr(KC, "log_path", lambda: tmp_path / "afile" / "kb.log")      # parent dir is a file: cannot create or write
    out = io.StringIO()
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=out) == 0 and json.loads(out.getvalue())["outcome"] == "created"


def test_merchant_with_reward_word_is_deals_question():
    # Fails if: "how much is the Amex new-customer bonus" matches neither a [gate] word nor merchant + category -> bypasses the KB and output gate, model answers from memory;
    # or a lone reward word (no merchant / category) is pulled into the deals gate
    cat = C.load()
    for q in ("Amex 新户奖励多少", "TD 新客 bonus 有多少", "Costco 新用户送什么礼卡", "信用卡新户奖励哪家高"):
        assert cat.is_deals_question(q), q
    for q in ("Mia 得了什么奖励", "Amazon 送货到了吗", "rogers 账单怎么这么贵", "Bell 的电话多少", "这周的奖励贴纸给了吗",
              "我的 Amex 首年年费是哪天扣的", "我的 Amex 奖励积分什么时候到账",            # questions about one's own account / bill
              "我在酒店捡到一张礼卡,应该交给谁"):                                         # category word + reward word does not count
        assert not cat.is_deals_question(q), q


# ---------------------------------------------------------------- review follow-ups

def test_set_status_readback_failure_is_unknown_and_checks_superseded_by(kb, monkeypatch):
    # Fails if: status write committed but DB unreachable on read-back -> raises a plain DB error (caller re-runs later as unwritten); read-back checks only status, not superseded_by
    # (when a concurrent supersede points elsewhere, the first committer sees the later committer's superseded and still reports success)
    a = kb.put(offer(end_day="2026-11-18"), src(), now=NOW - 5 * D)["offer"]
    real = kb.offer

    def gone(oid):
        raise BD.Unreachable("ssh 断了")
    monkeypatch.setattr(kb, "offer", gone)
    with pytest.raises(K.UnknownWrite):
        kb.set_status(a, "expired", "截止日 11月18日 已过", now=NOW)
    monkeypatch.setattr(kb, "offer", real)
    assert kb.offer(a["id"])["status"] == "expired"                       # it was actually written
    b = kb.put(offer(title="新一条 A"), src(url="https://x.example/a"), now=NOW)["offer"]
    c = kb.put(offer(title="新一条 B"), src(url="https://x.example/b"), now=NOW)["offer"]
    cur = kb.offer(a["id"])

    def raced(oid):                                                        # after my commit, before read-back, another supersede pointed at C
        if int(oid) == int(a["id"]):
            kb.pg.run(f"UPDATE gideon.deals_offer SET superseded_by = {c['id']}, version = version + 1 WHERE id = {a['id']};")
        return real(oid)
    monkeypatch.setattr(kb, "offer", raced)
    with pytest.raises(K.UnknownWrite):
        kb.set_status(cur, "superseded", f"已被 O{b['id']} 取代", now=NOW, superseded_by=b["id"])


def test_supersede_node_refresh_failure_after_status_write_is_not_fatal(kb, monkeypatch):
    # Fails if: supersede written and read back correctly, but a DB error during node-summary refresh raises -> caller re-runs / reports supersede failure (the sweep rewrites the summary later)
    a = kb.put(offer(), src(), now=NOW)["offer"]
    b = kb.put(offer(title="携号转网送 iPhone 17"), src(url="https://x.example/17"), now=NOW)["offer"]

    def boom(*x, **k):
        raise BD.Unreachable("ssh 断了")
    monkeypatch.setattr(kb, "refresh_node", boom)
    kb.supersede(a["id"], b["id"], now=NOW)
    got = kb.offer(a["id"])
    assert got["status"] == "superseded" and got["superseded_by"] == b["id"]


def test_kbctl_add_reports_new_ref_when_supersede_is_unknown(kb, monkeypatch, tmp_path):
    # Fails if: new entry stored but supersede outcome unknown (UnknownWrite / no DB reply) surfaces only as "unknown" without the already-written new id
    a = kb.put(offer(title="旧"), src(url="https://x.example/old"), now=NOW)["offer"]
    f = tmp_path / "o.json"
    f.write_text(json.dumps({"offer": offer(), "source": src(), "supersedes": [f"O{a['id']}"]}, ensure_ascii=False))

    def lost(*x, **k):
        raise K.UnknownWrite("读回失败")
    monkeypatch.setattr(kb, "supersede", lost)
    err, out = io.StringIO(), io.StringIO()
    monkeypatch.setattr(KC.sys, "stderr", err)
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=out) == 1
    new = next(o for o in kb.offers() if o["id"] != a["id"])
    assert json.loads(out.getvalue())["ref"] == f"O{new['id']}" and f"O{new['id']}" in err.getvalue()
    assert "outcome unknown" in err.getvalue()


def test_merge_rejects_start_after_end(kb):
    # Fails if: clean_offer checks only the single input, not the merged result -- stored deadline 11-30, new source gives only start 12-05 -> stored start after deadline (status still active)
    o = kb.put(offer(), src(at=NOW - 3 * D), now=NOW)["offer"]
    with pytest.raises(K.KBError):
        kb.put(offer(end_day=None, start_day="2026-12-05"), src(url="https://x.example/new", at=NOW - D), now=NOW)
    with pytest.raises(K.KBError):                                         # older sources only fill empty fields, and filled values are checked too
        kb.put(offer(end_day=None, start_day="2026-12-05"), src(url="https://x.example/old", at=NOW - 9 * D), now=NOW)
    got = kb.offer(o["id"])
    assert got["start_day"] is None and got["version"] == o["version"]
    assert [s["url"] for s in kb.sources([o["id"]])] == ["https://forums.redflagdeals.com/rogers-iphone-1"]   # never half-written
    ok = kb.put(offer(end_day=None, start_day="2026-11-25"), src(url="https://x.example/new", at=NOW - D), now=NOW)["offer"]
    assert ok["start_day"] == "2026-11-25" and ok["end_day"] == "2026-11-30"


def test_not_started_offer_is_listed_with_its_start_day(kb):
    # Fails if: derive ignores start date -- an offer starting 12-01 listed as active now, answer omits start date, drill-down fallback says "follow the steps above"
    up = kb.put(offer(start_day="2026-12-01", end_day="2026-12-31", title="12 月携号转网送 AirPods"),
                src(url="https://x.example/dec"), now=NOW)["offer"]
    assert up["status"] == "active" and "12月1日才开始" in up["status_reason"]
    nd = kb.put(offer(start_day="2026-12-01", end_day=None, title="Bell 12 月送 $50", node="telecom/bell", merchant="Bell"),
                src(url="https://x.example/bell-dec"), now=NOW)["offer"]
    now_ok = kb.put(offer(), src(), now=NOW)["offer"]
    res = kb.search(node="telecom/rogers", now=NOW)
    assert [v["ref"] for v in res["offers"]] == [f"O{now_ok['id']}", f"O{up['id']}"]       # already-started offers first
    v = next(x for x in res["offers"] if x["ref"] == f"O{up['id']}")
    assert v["not_started"] and v["status_note"] == "12月1日才开始,截止 12月31日"
    ans = CD.search({"node": "telecom/rogers"}, None, kb=kb, now=NOW)["answer"]
    line = next(ln for ln in ans.splitlines() if f"〔O{up['id']}〕" in ln)
    assert "12月1日" in line and "现在有 1 个" in ans and "1 个还没开始" in ans
    b = kb.search(node="telecom/bell", now=NOW)["offers"][0]
    assert b["status"] == "unverified" and b["status_note"].startswith("12月1日才开始,没写截止日期")
    det = CD.search({"offer": f"O{up['id']}"}, None, kb=kb, now=NOW)["answer"]
    assert "12月1日" in det and "按上面的步骤办" not in det.replace("12月1日开始后再按上面的步骤办", "")
    assert "现在还办不了" in det
    # start date reached: no longer says "starts on"
    later = kb.search(node="telecom/rogers", now=datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc))
    v2 = next(x for x in later["offers"] if x["ref"] == f"O{up['id']}")
    assert not v2["not_started"] and v2["status_note"] == "截止 12月31日"


def test_future_posted_time_does_not_mask_later_ended_report(kb):
    # Fails if: ended_of compares the raw posted_at -- a valid source with a future date (timezone / manual error) keeps overriding a later real "ended"
    first = kb.put(offer(), src(at=NOW + 30 * D), now=NOW)["offer"]
    s = kb.sources([first["id"]])[0]
    assert K._ts(s["posted_at"]) <= K._ts(s["fetched_at"]) <= NOW                # clamped to fetch time at ingest (fails if the future time is stored as-is)
    o = kb.put(offer(), src(url="https://x.example/dead", at=NOW + 12 * timedelta(hours=1), excerpt="已失效"), now=NOW + D)["offer"]
    assert o["status"] == "expired" and "来源说已结束" in o["status_reason"]
    legacy = [{"url": "https://x.example/a", "posted_at": (NOW + 30 * D).isoformat(), "fetched_at": NOW.isoformat(), "says_ended": False},
              {"url": "https://x.example/b", "posted_at": (NOW + D).isoformat(), "fetched_at": (NOW + D).isoformat(), "says_ended": True}]
    assert K.ended_of(legacy) is not None                                         # existing old data: ended_of clamps too (fails if only ingest clamps)


def test_legacy_future_posted_time_does_not_freeze_same_link(kb):
    # Fails if: old data has a future post time for the same link -> same-link ordering / SQL refetch check uses the raw time,
    # and a later real "ended" refetch of that link is discarded as old, leaving the offer active forever
    u = "https://x.example/orig"
    o = kb.put(offer(), src(url=u, at=NOW - 3 * D), now=NOW)["offer"]
    kb.pg.run(f"UPDATE gideon.deals_source SET posted_at = '{(NOW + 30 * D).isoformat()}'::timestamptz WHERE url = '{u}';")
    got = kb.put(offer(), src(url=u, at=NOW + D, excerpt="已失效"), now=NOW + D)["offer"]
    assert got["status"] == "expired"
    s = next(x for x in kb.sources([o["id"]]) if x["url"] == u)
    assert s["says_ended"] and K._ts(s["posted_at"]) <= K._ts(s["fetched_at"])


def test_set_status_write_without_reply_is_unknown(kb, monkeypatch):
    # Fails if: status write sent but no DB reply (BD.UnknownOutcome) re-raised as-is -> caller cannot tell "read failed before write (not written)" from "written, unconfirmed"
    a = kb.put(offer(end_day="2026-11-18"), src(), now=NOW - 5 * D)["offer"]
    real = kb.pg.run

    def lost(sql):
        out = real(sql)
        if sql.startswith("WITH u AS (UPDATE") and "'status'" in sql:
            raise BD.UnknownOutcome("psql 超过 20s 没返回")
        return out
    monkeypatch.setattr(kb.pg, "run", lost)
    with pytest.raises(K.UnknownWrite):
        kb.set_status(a, "expired", "截止日 11月18日 已过", now=NOW)


def test_kbctl_supersede_read_timeout_is_not_reported_unknown(kb, monkeypatch, tmp_path):
    # Fails if: a timeout reading the entry before supersede (no write sent yet) is reported as "unknown outcome, do not rerun" -- operator fears a write and skips the retry
    a = kb.put(offer(title="旧"), src(url="https://x.example/old"), now=NOW)["offer"]
    f = tmp_path / "o.json"
    f.write_text(json.dumps({"offer": offer(), "source": src(), "supersedes": [f"O{a['id']}"]}, ensure_ascii=False))
    real, n = kb.offer, []

    def slow(oid):
        if int(oid) == int(a["id"]):
            n.append(1)
            if len(n) == 2:                    # 1st is the pre-put check; 2nd is the old-entry read inside supersede
                raise BD.UnknownOutcome("psql 超过 20s 没返回")
        return real(oid)
    monkeypatch.setattr(kb, "offer", slow)
    err, out = io.StringIO(), io.StringIO()
    monkeypatch.setattr(KC.sys, "stderr", err)
    assert KC.main(["add", "--json", str(f)], kb=kb, now=NOW, out=out) == 1
    r = json.loads(out.getvalue())
    assert r["unknown"] is False and r["failed"] == f"O{a['id']}" and "supersede not marked" in err.getvalue()
    assert real(a["id"])["status"] == "active"


def test_node_summary_rewritten_when_offer_starts(kb):
    # Fails if: summary hash covers only id / version / status -- a node with one offer starting 12-01 sees no change on the start date, sweep skips it, summary keeps saying not started
    kb.put(offer(start_day="2026-12-01", end_day="2026-12-31", title="12 月携号转网送 AirPods"), src(url="https://x.example/dec"), now=NOW)
    assert "还没开始" in kb.node_rows()["telecom/rogers"]["summary"]
    kb.sweep(now=datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc))
    s = kb.node_rows()["telecom/rogers"]["summary"]
    assert "还没开始" not in s and "才开始" not in s and "截止 12月31日" in s


def test_round2_legacy_times_and_dates(kb):
    # Fails if: (1) old data has no post time and a future fetch time -> today's real "ended" for that link is discarded as old;
    # (2) a refetch without post time clamps the inherited future post time to this fetch -> old post looks fresh, overrides other sources' end notices, revives;
    # (3) an old-version merge with start after deadline stays active, and an undated end notice is rejected by the new merge check
    u = "https://x.example/nopost"
    o = kb.put(offer(), {"url": u, "fetched_at": (NOW - 3 * D).isoformat()}, now=NOW - 3 * D)["offer"]
    kb.pg.run(f"UPDATE gideon.deals_source SET fetched_at = '{(NOW + 30 * D).isoformat()}'::timestamptz WHERE url = '{u}';")
    assert kb.put(offer(), {"url": u, "fetched_at": NOW.isoformat(), "excerpt": "已失效"}, now=NOW)["offer"]["status"] == "expired"
    assert next(x for x in kb.sources([o["id"]]) if x["url"] == u)["says_ended"]

    a = "https://x.example/a-orig"
    p = kb.put(offer(title="Bell 送 $100 礼卡", node="telecom/bell", merchant="Bell"), src(url=a, at=NOW - 5 * D), now=NOW - 5 * D)["offer"]
    kb.pg.run(f"UPDATE gideon.deals_source SET posted_at = '{(NOW + 30 * D).isoformat()}'::timestamptz WHERE url = '{a}';")
    kb.put(offer(title="Bell 送 $100 礼卡", node="telecom/bell", merchant="Bell"),
           src(url="https://x.example/b-dead", at=NOW - 2 * D, excerpt="已失效"), now=NOW - 2 * D)
    got = kb.put(offer(title="Bell 送 $100 礼卡", node="telecom/bell", merchant="Bell"),
                 {"url": a, "fetched_at": NOW.isoformat(), "excerpt": "还能办"}, now=NOW)["offer"]
    assert got["status"] == "expired" and got["id"] == p["id"]

    q = kb.put(offer(title="Telus 送耳机", node="telecom/telus", merchant="Telus", end_day="2026-12-20"),
               src(url="https://x.example/telus"), now=NOW)["offer"]
    kb.pg.run(f"UPDATE gideon.deals_offer SET start_day = '2026-12-25' WHERE id = {q['id']};")           # contradictory dates from an old-version merge
    res = kb.search(node="telecom/telus", now=NOW)
    assert res["offers"] == [] and res["inactive"][0]["status"] == "stale" and "日期对不上" in res["inactive"][0]["status_reason"]
    dead = kb.put(offer(title="Telus 送耳机", node="telecom/telus", merchant="Telus", end_day=None),
                  src(url="https://x.example/telus-dead", at=NOW - D, excerpt="已失效"), now=NOW)["offer"]
    assert dead["status"] == "expired"


def test_write_dropped_over_ssh_is_unknown(kb, monkeypatch):
    # Fails if: a write over ssh that dropped after commit (ssh rc 255 -> backlogdb Unreachable) is treated as unwritten; a real non-ssh connection failure stays a plain DB error
    a = kb.put(offer(end_day="2026-11-18"), src(), now=NOW - 5 * D)["offer"]
    real = kb.pg.run

    def dropped(sql):
        out = real(sql)
        if sql.startswith("WITH u AS (UPDATE"):
            raise BD.Unreachable("ssh 连不上:Connection reset")
        return out
    monkeypatch.setattr(kb.pg, "run", dropped)
    monkeypatch.setattr(kb.pg, "via_ssh", True, raising=False)
    with pytest.raises(K.UnknownWrite):
        kb.set_status(a, "expired", "截止日 11月18日 已过", now=NOW)
    with pytest.raises(K.UnknownWrite):
        kb.put(offer(reward="月供减 $30"), src(url="https://x.example/new", at=NOW - D), now=NOW)
    monkeypatch.setattr(kb.pg, "via_ssh", False, raising=False)
    with pytest.raises(BD.Unreachable):
        kb.set_status(kb.offer(a["id"]), "stale", "x", now=NOW)
