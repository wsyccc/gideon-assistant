# -*- coding: utf-8 -*-
"""Deals method library: distilling methods from source conversations -- materials carry conversation times / code checks citations and quotes / conversion to put args / progress table / one end-to-end round /
model tiers in order (Codex -> Claude, never Qwen first). The DB is the throwaway PG from tests/pgtmp.py; models are always fakes; no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gideon.agents.base import AgentResult, Attempt
from gideon.deals import extract as X
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.deals import methods as M
from gideon.deals import mextract as MX
from gideon.deals import raw as R
from gideon.dev import backlogdb as BD

NOW = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)
D = timedelta(days=1)
HOST = "https://www.uscardforum.com"
OP = "Canadian Tire 用 Triangle Mastercard 买礼品卡,能拿 4% CT Money,买 $500 礼品卡就是 $20。"
REPLIES = [(2, "11-15 10:00", "alice", "我昨天去 CT 买了 $500 的礼品卡,CT Money 第二天就到了"),
           (3, "11-16 09:30", "bob", "店员说一次最多买 $1000"),
           (4, "11-17 21:00", "carol", "求问是哪家店?")]


def thread_row(tid="9001", op=OP, replies=REPLIES, title="Canadian Tire 礼品卡拿 CT Money", posted=NOW - 3 * D):
    th = {"op": op, "op_author": "op", "title": title, "link": f"{HOST}/t/ct-gc/{tid}",
          "posts": [{"n": n, "at": at, "author": a, "text": t, "own": t} for n, at, a, t in replies]}
    return {"id": 0, "source_id": "uscardforum-wanka", "kind": "forum", "item_key": tid, "url": f"{HOST}/t/ct-gc/{tid}",
            "title": title, "meta": {"thread": th}, "posted_at": posted.isoformat(), "fetched_at": NOW.isoformat()}


def good_method(**kw) -> dict:
    m = {"node": "gift-card/canadian-tire", "same_as": "", "title": "CT 用 Triangle 买礼品卡拿 CT Money",
         "what": "在 Canadian Tire 用 Triangle Mastercard 买礼品卡,拿 4% CT Money", "conditions": "",
         "steps": ["用 Triangle Mastercard 买 $500 礼品卡", "CT Money 第二天就到了"], "risks": "店员说一次最多买 $1000", "gain": "4% CT Money",
         "regions": ["CA"], "src": {"title": [1], "what": [1], "steps": [1, 2], "risks": [3], "gain": [1], "regions": [1]},
         "mentions": [1, 3], "feedback": [{"n": 2, "verdict": "works", "quote": "我昨天去 CT 买了 $500 的礼品卡"}]}
    m.update(kw)
    return m


@pytest.fixture
def mats():
    return X.cloud_safe(MX.materials_of(thread_row()))


# ---------------------------------------------------------------- materials

def test_materials_carry_conversation_times_with_year_from_latest_post():
    # Fails if: a reply's "MM-DD HH:MM" year is inferred from now (an old cross-year thread lands in this year) / opening post has no time / per-post links lose the post number
    row = thread_row(replies=[(2, "12-30 10:00", "a", "去年底买的"), (3, "01-02 09:00", "b", "新年又买了")],
                     posted=datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc))
    ms = MX.materials_of(row)
    assert [m["n"] for m in ms] == [1, 2, 3] and ms[1]["url"].endswith("/9001/2")
    assert ms[1]["at"].date().isoformat() == "2026-12-30" and ms[2]["at"].date().isoformat() == "2027-01-02"
    assert ms[0]["at"] == ms[1]["at"]                 # opening post has no own time: use the earliest reply (lower bound)
    with pytest.raises(X.ExtractError):
        MX.materials_of({"url": "https://x", "meta": {}})


def test_materials_of_hotmail_offer_row():
    # Fails if: offer rows classified from Hotmail (meta.mail) are not recognized by the method queue -- they fill each round's newest rows, raise, and starve real threads;
    #          send time not used as conversation time / rows without send time treated as timed feedback
    row = {"url": "email:hotmail-alt:ab12", "title": "RBC 开户送 $300", "posted_at": (NOW - D).isoformat(),
           "fetched_at": NOW.isoformat(), "meta": {"mail": {"title": "RBC 开户送 $300", "from": "RBC", "text": "开户存 $1000 满 90 天送 $300"}}}
    ms = MX.materials_of(row)
    assert len(ms) == 1 and ms[0]["at"] == NOW - D and not ms[0]["untimed"] and ms[0]["label"].startswith("邮件(发件人 RBC)")
    ms = MX.materials_of({**row, "posted_at": None})
    assert ms[0]["at"] == NOW and ms[0]["untimed"]


# ---------------------------------------------------------------- code check

def test_check_accepts_good_and_normalises_quote_whitespace(mats):
    # Fails if: a valid distillation is rejected (wasted Codex run) / quotes rejected for whitespace/newline differences
    cat = M.load()
    assert MX.check({"methods": [good_method()]}, mats, cat, {}) is None
    q = good_method(feedback=[{"n": 2, "verdict": "works", "quote": "我昨天去CT 买了\n$500 的礼品卡"}])
    assert MX.check({"methods": [q]}, mats, cat, {}) is None
    assert MX.check({"methods": []}, mats, cat, {}) is None


@pytest.mark.parametrize("bad, why", [
    (dict(feedback=[{"n": 2, "verdict": "works", "quote": "CT Money 秒到账,稳得很"}]), "不在材料"),
    (dict(feedback=[{"n": 3, "verdict": "works", "quote": "我昨天去 CT 买了 $500 的礼品卡"}]), "不在材料"),
    (dict(feedback=[{"n": 2, "verdict": "great", "quote": "我昨天去 CT 买了 $500 的礼品卡"}]), "verdict"),
    (dict(feedback=[{"n": 9, "verdict": "works", "quote": "我昨天去 CT 买了"}]), "材料编号"),
    (dict(steps=["用 Triangle 买 $800 礼品卡"]), "金额"),
    (dict(gain="5% CT Money"), "金额"),
    (dict(node="gift-card/nope"), "不在目录"),
    (dict(same_as="M77"), "已有方法表"),
    (dict(src={"title": [1], "what": [1], "gain": [1], "risks": [3], "regions": [1]}), "steps 写了值却没在 src"),
    (dict(src={"title": [1], "what": [1], "steps": [1, 2], "risks": [7], "gain": [1], "regions": [1]}), "不存在的材料"),
    (dict(src={"title": [1], "what": [1], "steps": [1, 2], "risks": [3], "gain": [1], "regions": [[]]}), "不存在的材料"),
    (dict(src={"title": [1], "what": [1], "steps": [1, 2], "risks": [3], "gain": [1]}), "regions 写了值却没在 src"),
    (dict(src={"title": [1], "what": [1], "steps": [1, 2], "risks": [3], "gain": [1], "regions": [1], "color": [1]}), "不是字段名"),
    (dict(gain="x" * 301), "超过"),
    (dict(mentions=[], feedback=[]), "来源对话"),
    (dict(regions=["EU"]), "regions"),
    (dict(title=""), "title"),
])
def test_check_rejects(mats, bad, why):
    # Fails if: invented quotes / quotes from another post / invented amounts / off-catalog nodes / invented same_as / missing citations / no source conversation get stored
    got = MX.check({"methods": [good_method(**bad)]}, mats, M.load(), {})
    assert got and why in got, got


def test_check_same_as_must_match_node_and_not_repeat(mats):
    # Fails if: same_as merges into another channel's method / one existing method written twice (puts overwrite each other) / too many methods
    known = {"M5": {"node": "gift-card/dollarama", "title": "x", "what": "", "steps": [], "status": "active", "status_reason": ""},
             "M6": {"node": "gift-card/canadian-tire", "title": "y", "what": "", "steps": [], "status": "active", "status_reason": ""}}
    cat = M.load()
    assert "同节点" in MX.check({"methods": [good_method(same_as="M5")]}, mats, cat, known)
    assert MX.check({"methods": [good_method(same_as="M6", title="y")]}, mats, cat, known) is None
    assert "写了两次" in MX.check({"methods": [good_method(same_as="M6"), good_method(same_as="M6")]}, mats, cat, known)
    assert "最多" in MX.check({"methods": [good_method()] * 4}, mats, cat, known)


def test_to_put_sources_from_mentions_and_feedback(mats):
    # Fails if: source conversation misses the cited posts / a post with several verdicts keeps only the good news / conversation time lost / same_as not turned into an id / new method key unstable
    row = {**thread_row(), "id": 12}
    m = good_method(feedback=[{"n": 2, "verdict": "works", "quote": "我昨天去 CT 买了 $500 的礼品卡"},
                              {"n": 2, "verdict": "dead", "quote": "CT Money 第二天就到了"}])
    method, sources, mid = MX.to_put(m, mats, row, 0)
    assert mid is None and method["key"] == M.raw_key("uscardforum-wanka", "9001", 0) == MX.to_put(m, mats, row, 0)[0]["key"]
    assert [(s["url"].rsplit("/", 1)[-1], s["verdict"]) for s in sources] == [("9001", "mention"), ("2", "dead"), ("3", "mention")]
    assert sources[1]["said_at"].isoformat().startswith("2026-11-15") and sources[1]["raw_id"] == 12
    assert method["field_src"]["risks"].endswith("/3")
    assert MX.to_put(good_method(same_as="M6"), mats, row, 0)[2] == 6


# ---------------------------------------------------------------- model tiers

def _res(ok, data=None, status="ok", backend="codex"):
    return AgentResult(ok=ok, backend=backend, data=data, attempts=[Attempt(backend, status)])


def test_make_agent_tiers_codex_then_claude_and_retries_with_reason(mats):
    # Fails if: Qwen tried first / invalid output retried on the same tier without the reason / an unavailable tier does not fall through / total failure not reported honestly
    calls = []
    good = {"methods": [good_method()]}
    bad = {"methods": [good_method(gain="9% CT Money")]}

    def fn(task, chain):
        calls.append((chain, task.name, "上一次交回的被代码核对打回" in task.prompt))
        return _res(True, bad if len(calls) == 1 else good)
    ag = MX.make_agent(run_agent_fn=fn, log=lambda s: None)
    cat = M.load()
    data, note = ag(MX.prompt(mats, cat, {}, NOW.date()), lambda d: MX.check(d, mats, cat, {}), MX.KEYS)
    assert data == good and calls == [(("codex",), "deals-methods", False), (("codex",), "deals-methods", True)] and "codex" in note
    calls.clear()

    def down(task, chain):
        calls.append(chain)
        return _res(False, status="unavailable") if chain != ("claude",) else _res(True, good, backend="claude")
    data, _ = MX.make_agent(run_agent_fn=down, log=lambda s: None)("p", lambda d: MX.check(d, mats, cat, {}), MX.KEYS)
    assert data == good and calls == [("codex",), ("agy",), ("claude",)]          # agy sits in the middle
    data, note = MX.make_agent(run_agent_fn=lambda t, chain: _res(False, status="rate_limited"), log=lambda s: None)(
        "p", lambda d: None, MX.KEYS)
    assert data is None and "rate_limited" in note


# ---------------------------------------------------------------- one end-to-end round (throwaway PG)

@pytest.fixture
def dbs(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    pg = c.pg("gideon_rw", name)
    return M.MethodKB(pg), MX.Progress(pg), R.RawStore(pg)


def _add(store, row):
    got, _ = store.add(source_id=row["source_id"], kind=row["kind"], item_key=row["item_key"], url=row["url"], title=row["title"],
                       body="x", meta=row["meta"], posted_at=K._ts(row["posted_at"]), fetched_at=NOW)
    return got


def test_run_extracts_then_later_dead_report_flips_method_and_elsa_says_dead(dbs):
    # end-to-end replay: first thread says it works -> stored active; a later thread reports it dead (same_as) -> same method marked dead with the quote in history;
    # threads not touching the method catalog do not call the model; Elsa says it is dead. Fails if any step is missing / dead still answered as active
    mkb, prog, store = dbs
    _add(store, thread_row())
    later = thread_row(tid="9002", title="CT 礼品卡还能拿 CT Money 吗", posted=NOW - D,
                       op="CT 礼品卡还能用 Triangle 拿 CT Money 吗?",
                       replies=[(2, "11-19 08:00", "dave", "已经不行了,CT 改规则了,买礼品卡不给 CT Money")])
    _add(store, {**thread_row(tid="7"), "title": "Pixel 11 at Best Buy", "meta": {"thread": {
        "op": "Pixel 11 is $499 at Best Buy this week", "op_author": "x", "title": "Pixel 11 at Best Buy", "link": f"{HOST}/t/p/7",
        "posts": []}}, "item_key": "7", "url": f"{HOST}/t/p/7"})
    seen = []

    def agent(text, check, keys, deadline=None):
        seen.append(text)
        if "改规则" in text:
            ref = next(r for r in ("M1", "M2", "M3") if f"- {r}〔" in text)
            d = {"methods": [{"node": "gift-card/canadian-tire", "same_as": ref, "title": "CT 用 Triangle 买礼品卡拿 CT Money",
                              "what": "", "conditions": "", "steps": [], "risks": "", "gain": "", "regions": [], "src": {},
                              "mentions": [1], "feedback": [{"n": 2, "verdict": "cut", "quote": "已经不行了,CT 改规则了"}]}]}
        else:
            d = {"methods": [good_method()]}
        assert check(d) is None, check(d)
        return d, "codex distilled"
    r = MX.run(mkb, prog, agent, now=NOW - 2 * D, max_n=1, max_tries=3, log=lambda s: None)
    assert r["processed"][0]["status"] == "skipped" and seen == []              # newest first: the Pixel thread is off-catalog, model not called
    r = MX.run(mkb, prog, agent, now=NOW - 2 * D, max_n=5, max_tries=3, log=lambda s: None)
    assert [p["status"] for p in r["processed"]] == ["done"] and len(seen) == 1
    m = mkb.methods()[0]
    assert m["status"] == "active" and m["status_reason"] == "11月15日有人说有效"
    _add(store, later)
    r = MX.run(mkb, prog, agent, now=NOW, max_n=5, max_tries=3, log=lambda s: None)
    assert [p["status"] for p in r["processed"]] == ["done"] and "- M1〔gift-card/canadian-tire〕" in seen[-1]
    m = mkb.method(m["id"])
    assert m["status"] == "dead" and m["status_reason"] == "11月19日有人说被砍了"
    assert "已经不行了" in mkb.history(m["id"])[-1]["reason"]
    res = mkb.search(query="Canadian Tire 礼品卡怎么刷", now=NOW)
    from gideon.deals import manswer as MA
    ans = MA.render(res)
    assert res["methods"] == [] and "已失效" in ans and G.problem(ans, G.ctx_of({**res, "answer": ans}, "Canadian Tire 礼品卡怎么刷")) is None
    assert MX.run(mkb, prog, agent, now=NOW, max_n=5, max_tries=3, log=lambda s: None)["processed"] == []   # all processed


def test_failures_count_tries_and_unknown_is_never_retried(dbs, monkeypatch):
    # Fails if: model failures not counted / keeps calling past the cap / outcome-unknown put re-run next round / a (pre-write) DB error blocks re-entry next round
    mkb, prog, store = dbs
    raw = _add(store, thread_row())
    def fails(text, check, keys, deadline=None):
        return None, "codex:rate_limited"
    for i in range(3):
        MX.run(mkb, prog, fails, now=NOW, max_n=5, max_tries=3, log=lambda s: None)
    assert prog.get(raw["id"])["status"] == "gave_up" and prog.get(raw["id"])["tries"] == 3
    assert MX.run(mkb, prog, fails, now=NOW, max_n=5, max_tries=3, log=lambda s: None)["processed"] == []
    raw2 = _add(store, thread_row(tid="9003"))
    def ok(text, check, keys, deadline=None):
        return {"methods": [good_method()]}, "codex"
    monkeypatch.setattr(mkb, "put", lambda *a, **k: (_ for _ in ()).throw(BD.SqlError("db refused")))
    r = MX.run(mkb, prog, ok, now=NOW, max_n=5, max_tries=3, log=lambda s: None)
    assert r["errors"] == 1 and prog.get(raw2["id"])["status"] == "extracted"
    monkeypatch.setattr(mkb, "put", lambda *a, **k: (_ for _ in ()).throw(K.UnknownWrite("readback mismatch")))
    called = []
    MX.run(mkb, prog, lambda *a, **k: called.append(1) or ok(*a), now=NOW, max_n=5, max_tries=3, log=lambda s: None)
    assert called == [] and prog.get(raw2["id"])["status"] == "unknown"        # extracted re-entry does not call the model again; unknown outcome stays unknown
    assert MX.run(mkb, prog, ok, now=NOW, max_n=5, max_tries=3, log=lambda s: None)["processed"] == []


def test_progress_version_conflict_and_not_ready(dbs, pgdb):
    # Fails if: a stale version can overwrite someone else's fresh progress / model called when the migration has not run
    mkb, prog, store = dbs
    raw = _add(store, thread_row())
    row = prog.raw(raw["id"])
    prog.update(row, status="skipped")
    with pytest.raises(MX.MethodRawConflict):
        prog.update(row, status="failed")                # mstate in row is still None (stale): inserting again = conflict
    fresh = prog.raw(raw["id"])
    newer = prog.update(fresh, status="new")
    with pytest.raises(MX.MethodRawConflict):
        prog.update(fresh, status="failed")
    assert newer["mstate"]["status"] == "new"

    class NotReady:
        cat = M.load()

        def ready(self):
            return False
    assert MX.run(NotReady(), prog, lambda *a: pytest.fail("the model must not be called before the migration has run"), now=NOW, max_n=2, max_tries=3)["ready"] is False


# ---------------------------------------------------------------- review regressions (1), one lock per fix

def test_quote_must_be_authors_own_words_and_op_feedback_is_mention_only():
    # Fails if: a pure quote-reply today registers an old "it worked" as today's works / opening-post feedback uses its inferred time as recent feedback
    row = thread_row(replies=REPLIES[:2] + [(5, "11-19 09:30", "dan", "[quote]我昨天去 CT 买了 $500 的礼品卡[/quote] 真的吗")])
    row["meta"]["thread"]["posts"][2]["own"] = "真的吗"
    ms = MX.cloud_safe(MX.materials_of(row))
    quoted = good_method(feedback=[{"n": 4, "verdict": "works", "quote": "我昨天去 CT 买了 $500 的礼品卡"}])
    assert "作者自己的话" in MX.check({"methods": [quoted]}, ms, M.load(), {})
    op_fb = good_method(feedback=[{"n": 1, "verdict": "works", "quote": "能拿 4% CT Money"}])
    assert MX.check({"methods": [op_fb]}, ms, M.load(), {}) is None
    _, sources, _ = MX.to_put(op_fb, ms, {**row, "id": 1}, 0)
    assert next(s for s in sources if s["url"].endswith("/9001"))["verdict"] == "mention"


def test_to_put_field_times_follow_cited_materials_and_same_as_keeps_title(mats):
    # Fails if: field times taken from the newest segment of the batch / same_as renames using the model's paraphrased title
    method, _, _ = MX.to_put(good_method(), mats, {**thread_row(), "id": 3}, 0)
    assert method["field_at"]["risks"].startswith("2026-11-16") and method["field_at"]["steps"].startswith("2026-11-15")
    method, _, mid = MX.to_put(good_method(same_as="M6", title="模型改的名字"), mats, {**thread_row(), "id": 3}, 0)
    assert mid == 6 and method["title"] == ""


def test_process_refuses_final_rows_cleans_nul_and_respects_deadline(dbs):
    # Fails if: manual extract --write replays outcome-unknown / already-stored rows / \u0000 in model JSON blocks the progress write / an unbounded round holds ingest.lock
    mkb, prog, store = dbs
    raw = _add(store, thread_row())
    def nul(text, check, keys, deadline=None):
        return {"methods": [good_method(what="在 Canadian Tire 用 Triangle Mastercard 买礼品卡\u0000,拿 4% CT Money")]}, "codex"
    r = MX.run(mkb, prog, nul, now=NOW, max_n=5, max_tries=3, log=lambda s: None)
    assert r["processed"][0]["status"] == "done" and "\x00" not in mkb.methods()[0]["what"]
    with pytest.raises(K.KBError):
        MX.process(prog.raw(raw["id"]), mkb=mkb, prog=prog, agent=nul, now=NOW, max_tries=3)
    _add(store, thread_row(tid="9004"))
    t = [0.0]
    r = MX.run(mkb, prog, nul, now=NOW, max_n=5, max_tries=3, log=lambda s: None, max_seconds=60, clock=lambda: t[0])
    assert r.get("out_of_time") and r["processed"] == []
    asked = []

    def fn(task, chain):
        asked.append(task.timeout_sec)
        return _res(True, {"methods": []})
    ag = MX.make_agent(run_agent_fn=fn, log=lambda s: None, clock=lambda: 100.0)
    assert ag("p", lambda d: None, MX.KEYS, deadline=150.0) == (None, "codex: out of time this round, not called")
    assert ag("p", lambda d: None, MX.KEYS, deadline=400.0)[0] == {"methods": []} and asked == [300]


# ---------------------------------------------------------------- review regressions (2)

def test_round2_check_fixes(mats):
    # Fails if: a quote explicitly saying it failed is marked works / NUL inside an amount, removed after checking, becomes an unsourced number / an unparseable post's feedback borrows the newest post's time
    cat = M.load()
    neg = good_method(feedback=[{"n": 2, "verdict": "works", "quote": "CT Money 第二天就到了"}])
    assert MX.check({"methods": [neg]}, mats, cat, {}) is None
    row = thread_row(replies=[(2, "11-15 10:00", "a", "这次没有做成,CT Money 没到")])
    ms = MX.cloud_safe(MX.materials_of(row))
    bad = good_method(steps=[], src={"title": [1], "what": [1], "gain": [1], "regions": [1]}, risks="", mentions=[1],
                      feedback=[{"n": 2, "verdict": "works", "quote": "这次没有做成"}])
    assert "说的是没成" in MX.check({"methods": [bad]}, ms, cat, {})
    rec = MX.extract(mats, agent=lambda text, check, keys, **k: (
        ({"methods": [good_method(gain="4% CT Money", steps=["买 $100\u00000 礼品卡"])]} if not check(
            {"methods": [good_method(gain="4% CT Money", steps=["买 $100\u00000 礼品卡"])]}) else None), "x"),
        cat=cat, known={}, today=NOW.date())
    assert rec["ok"] is False
    row = thread_row(replies=[(2, "昨天", "a", "我昨天去 CT 买了 $500 的礼品卡,CT Money 第二天就到了")])
    ms = MX.cloud_safe(MX.materials_of(row))
    _, sources, _ = MX.to_put(good_method(src={"title": [1], "what": [1], "steps": [1, 2], "gain": [1], "regions": [1]}, risks="",
                                          mentions=[1]), ms, {**row, "id": 1}, 0)
    assert next(s for s in sources if s["url"].endswith("/2"))["verdict"] == "mention"


def test_round2_queue_and_deadline(dbs):
    # Fails if: distilled-but-unstored rows queue behind new messages forever / a round out of time without calling the model counts as a failure
    mkb, prog, store = dbs
    r1 = _add(store, thread_row(tid="1001"))
    row = prog.raw(r1["id"])
    prog.update(row, status="extracted", tries=1, result={"methods": [], "materials": []})
    for t in ("1002", "1003"):
        _add(store, thread_row(tid=t))
    assert prog.todo(1, 3)[0]["id"] == r1["id"]
    r4 = _add(store, thread_row(tid="1004"))
    out = MX.process(prog.raw(r4["id"]), mkb=mkb, prog=prog, agent=lambda *a, **k: (None, "codex:" + MX.OUT_OF_TIME), now=NOW,
                     max_tries=3, log=lambda s: None)
    assert out.get("mstate") is None and prog.get(r4["id"]) is None


def test_round3_untimed_survives_saved_result_and_negated_prefix(mats):
    # Fails if: untimed is lost when storing distillation results, so the real put (put_all reads stored results) treats untimed posts as dated feedback /
    # the model clipping a positive phrase out of a negative sentence gets marked works
    row = thread_row(replies=[(2, "昨天", "a", "我昨天去 CT 买了 $500 的礼品卡,CT Money 第二天就到了")])
    ms = MX.cloud_safe(MX.materials_of(row))
    rec = MX.extract(ms, agent=lambda *a, **k: ({"methods": [good_method(risks="", src={"title": [1], "what": [1], "steps": [1, 2],
                                                                                         "gain": [1], "regions": [1]}, mentions=[1])]}, "x"),
                     cat=M.load(), known={}, today=NOW.date())
    assert rec["ok"] and next(x for x in rec["materials"] if x["n"] == 2)["untimed"] is True
    _, sources, _ = MX.to_put(rec["methods"][0], rec["materials"], {**row, "id": 1}, 0)
    assert next(s for s in sources if s["url"].endswith("/2"))["verdict"] == "mention"
    row = thread_row(replies=[(2, "11-15 10:00", "a", "这次没能成功拿到返现,白跑一趟")])
    ms = MX.cloud_safe(MX.materials_of(row))
    bad = good_method(steps=[], risks="", src={"title": [1], "what": [1], "gain": [1], "regions": [1]}, mentions=[1],
                      feedback=[{"n": 2, "verdict": "works", "quote": "成功拿到返现"}])
    assert "说的是没成" in MX.check({"methods": [bad]}, ms, M.load(), {})


def test_round4_field_time_ignores_inferred_times(mats):
    # Fails if: fields supported only by the opening post (inferred time) use that inferred time as evidence time, overriding newer explicitly-dated values
    m = good_method(src={"title": [1], "what": [1], "steps": [1, 2], "risks": [3], "gain": [1], "regions": [1]})
    method, _, _ = MX.to_put(m, mats, {**thread_row(), "id": 3}, 0)
    assert method["field_at"]["what"] == MX.UNDATED and method["field_at"]["steps"].startswith("2026-11-15")


def test_materials_of_wechat_chat_have_exact_times_and_own():
    # Fails if: a WeChat group block yields no method material, times are not tz-aware datetimes (status depends on time), or own includes the quoted message (a quote treated as the sender's feedback)
    chat = {"group": "示例VIP群", "msgs": [
        {"n": 1, "svr": "1", "at": "2026-11-19T18:00:00+00:00", "who": "群友A", "text": "CT 礼卡 4% 还行", "own": "CT 礼卡 4% 还行",
         "url": "wechat:示例VIP群:1"},
        {"n": 2, "svr": "2", "at": "坏时间", "who": "群友B", "text": "做成了", "own": "做成了", "url": "wechat:示例VIP群:2",
         "q": {"who": "群友A", "text": "CT 礼卡 4% 还行", "svr": "1"}},
        {"n": 3, "svr": "3", "at": "2026-11-19T19:00:00+00:00", "who": "群友C", "text": "〔聊天记录〕甲: 这次做成了", "own": "", "fwd": True,
         "url": "wechat:示例VIP群:3"}]}
    row = {"meta": {"chat": chat}, "url": "wechat:示例VIP群:2", "kind": "wechat", "posted_at": NOW.isoformat(), "fetched_at": NOW.isoformat()}
    mats = MX.materials_of(row)
    assert mats[0]["at"] == datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc) and not mats[0].get("untimed")
    assert mats[1]["own"] == "做成了" and mats[1]["untimed"] and mats[1]["at"] == NOW
    assert mats[2]["untimed"] and mats[2]["own"] == ""          # forwarded content: recorded only as "mention"; must not borrow the forward time as new feedback / new fields
    assert MX.KIND_OF["wechat"] == "wechat"


def test_short_feedback_ok_only_when_it_is_the_whole_message():
    # Fails if: a whole-message three-character verdict in a group chat can never be stored, or three characters clipped from a long sentence also pass
    chat = {"group": "g", "msgs": [
        {"n": 1, "svr": "1", "at": "2026-11-19T18:00:00+00:00", "who": "群友A", "url": "wechat:g:1",
         "text": "Canadian Tire 用 Triangle Mastercard 买礼品卡,能拿 4% CT Money", "own": "Canadian Tire 用 Triangle Mastercard 买礼品卡,能拿 4% CT Money"},
        {"n": 2, "svr": "2", "at": "2026-11-19T19:00:00+00:00", "who": "群友B", "text": "到账了", "own": "到账了", "url": "wechat:g:2"},
        {"n": 3, "svr": "3", "at": "2026-11-19T19:10:00+00:00", "who": "群友C", "text": "我的也到账了昨天", "own": "我的也到账了昨天",
         "url": "wechat:g:3"}]}
    ms = X.cloud_safe(MX.materials_of({"meta": {"chat": chat}, "url": "wechat:g:3", "kind": "wechat",
                                       "posted_at": NOW.isoformat(), "fetched_at": NOW.isoformat()}))
    base = dict(src={"title": [1], "what": [1], "gain": [1], "regions": [1]}, steps=[], risks="", mentions=[1], regions=["CA"])
    ok = good_method(**base, feedback=[{"n": 2, "verdict": "works", "quote": "到账了"}])
    assert MX.check({"methods": [ok]}, ms, M.load(), {}) is None
    cut = good_method(**base, feedback=[{"n": 3, "verdict": "works", "quote": "到账了"}])
    assert "原话" in (MX.check({"methods": [cut]}, ms, M.load(), {}) or "")


def test_to_put_caps_sources_keeping_feedback():
    # Fails if: a method in one chat block cites more segments than the store cap: the whole item is rejected (or feedback dropped, leaving only "mention")
    msgs = [{"n": i, "svr": str(i), "at": f"2026-11-19T{10 + i // 60:02d}:{i % 60:02d}:00+00:00", "who": "群友A",
             "text": f"Canadian Tire 礼品卡 第{i}条", "own": f"Canadian Tire 礼品卡 第{i}条", "url": f"wechat:g:{i}"} for i in range(1, 41)]
    row = {"id": 5, "meta": {"chat": {"group": "g", "msgs": msgs}}, "url": "wechat:g:40", "kind": "wechat", "source_id": "wechat:g",
           "item_key": "u:1", "title": "t", "posted_at": NOW.isoformat(), "fetched_at": NOW.isoformat()}
    ms = MX.materials_of(row)
    m = good_method(mentions=list(range(1, 41)), feedback=[{"n": 1, "verdict": "works", "quote": "Canadian Tire 礼品卡 第1条"}],
                    src={"title": [1]})
    _, sources, _ = MX.to_put(m, ms, row, 0)
    assert len(sources) == M.SOURCES_MAX and any(s["verdict"] == "works" for s in sources)
    assert "wechat:g:40" in {s["url"] for s in sources}                # keep the newest "mention"


def test_to_put_cap_keeps_ban_report_over_newer_works():
    # Fails if: sources over the cap are cut purely by time, so an in-window ban report is pushed out by 30 newer "it worked" and the method is judged risk-free
    msgs = [{"n": i, "svr": str(i), "at": f"2026-11-19T{10 + i // 60:02d}:{i % 60:02d}:00+00:00", "who": "群友A",
             "text": f"Canadian Tire 礼品卡 做成了第{i}次", "own": f"Canadian Tire 礼品卡 做成了第{i}次", "url": f"wechat:g:{i}"}
            for i in range(1, 36)]
    row = {"id": 5, "meta": {"chat": {"group": "g", "msgs": msgs}}, "url": "wechat:g:35", "kind": "wechat", "source_id": "wechat:g",
           "item_key": "u:1", "title": "t", "posted_at": NOW.isoformat(), "fetched_at": NOW.isoformat()}
    ms = MX.materials_of(row)
    fb = [{"n": 1, "verdict": "ban", "quote": msgs[0]["own"]}] + [{"n": i, "verdict": "works", "quote": msgs[i - 1]["own"]}
                                                                  for i in range(2, 36)]
    _, sources, _ = MX.to_put(good_method(mentions=[], feedback=fb, src={"title": [1]}), ms, row, 0)
    assert len(sources) == M.SOURCES_MAX and any(s["verdict"] == "ban" for s in sources)


def test_whole_message_exemption_only_for_short_ones():
    # Fails if: the "quote = whole message" exemption also covers long messages (truncated past QUOTE_MAX, losing the sentence that supports the verdict)
    long = "Canadian Tire 礼品卡做成了," + "细节" * 200
    chat = {"group": "g", "msgs": [{"n": 1, "svr": "1", "at": "2026-11-19T18:00:00+00:00", "who": "群友A", "text": long, "own": long,
                                     "url": "wechat:g:1"}]}
    ms = X.cloud_safe(MX.materials_of({"meta": {"chat": chat}, "url": "wechat:g:1", "kind": "wechat",
                                       "posted_at": NOW.isoformat(), "fetched_at": NOW.isoformat()}))
    m = good_method(src={"title": [1]}, steps=[], risks="", gain="", what="", regions=[], mentions=[1],
                    feedback=[{"n": 1, "verdict": "works", "quote": long}])
    assert "原话" in (MX.check({"methods": [m]}, ms, M.load(), {}) or "")
