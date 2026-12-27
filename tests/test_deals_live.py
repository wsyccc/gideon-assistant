# -*- coding: utf-8 -*-
"""Deals live search: KB didn't answer -> deals.search starts a background live search and the reply says searching /
searched; the background job searches forum tag RSS + web search,
filters / ranks / composes the DM (passes the plain-language gate, with original post links and post dates) ->
notify.owner_push -> records the result; the same question is deduped.
Replays a real owner question. The DB is the throwaway PG from tests/pgtmp.py; process spawning / network / push are all
injected fakes. Question texts are Chinese by design."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.agents.base import AgentResult, Attempt
from gideon.connectors import deals as CD
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.deals import catalog as C
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.deals import live as L
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # the day the owner asked (local morning)
D = timedelta(days=1)
#: The owner's original question in the Elsa thread (read back via feishu.recent_threads)
Q1123 = "你帮我去撸毛论坛和美卡101或者其他source看看 现在有没有可用的chase的csr的那个stubhub的报销 怎么撸出来？"
#: Opening of the reply the model wrote after searching the web itself that day, replaced by the exit gate with
#: "nothing recorded... not guessing"
REPLY1123 = ("Alex，先说结论：**撸毛知识库里目前没有收录这条 offer**，所以没有 O 编号可给。下面是我从网上（美卡论坛 + Chase 官网 + 攻略站）"
             "查到的参考信息，**不是知识库验证过的**，仅供参考：\n\n---\n\n**Chase Sapphire Reserve StubHub Credit（网上查到的，非 KB 收录）**\n\n"
             "- 权益：CSR 每年 $300 statement credit，分 1–6 月和 7–12 月各 $150")

spec = importlib.util.spec_from_file_location("deals_live_job", ROOT / "services" / "deals_kb" / "live.py")
J = importlib.util.module_from_spec(spec)
spec.loader.exec_module(J)


def NO_MODEL(task, chain):
    """Fake runner: every tier unavailable (CLI cases only check search / record / push, never start real Codex / Claude;
    wiring and summarising are tested in test_deals_answer)."""
    return AgentResult(ok=False, attempts=[Attempt(chain[0], "unavailable", "测试不调模型")])


@pytest.fixture
def kb(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return K.KB(c.pg("gideon_rw", name))


class Spawn:
    def __init__(self, fail: Exception | None = None):
        self.jobs, self.fail = [], fail

    def __call__(self, job: str) -> None:
        self.jobs.append(job)
        if self.fail:
            raise self.fail


class Ctx:
    def __init__(self, actor="alex", principal="feishu:ou_alex"):
        self.actor, self.principal = actor, principal

    def now(self):
        return NOW


def offer(**kw):
    o = {"node": "card-bonus/chase", "merchant": "Chase", "title": "Sapphire Preferred 开卡 75k", "reward": "75k 点",
         "end_day": "2026-11-30", "regions": ["US"]}
    o.update(kw)
    return o


def src(url="https://www.uscardforum.com/t/topic/1", at=NOW - 2 * D, **kw):
    return {"url": url, "kind": "forum", "title": "csp 75k", "posted_at": at.isoformat(), **kw}


# ---------------------------------------------------------------- real formats of forum tag RSS / web search (shapes captured from the server)

def item(tid: int, title: str, body: str, pub: str, cat: str = "信用卡", host: str = "www.uscardforum.com") -> str:
    link = f"https://{host}/t/topic/{tid}"
    return (f"<item><title>{title}</title><dc:creator><![CDATA[x]]></dc:creator><category>{cat}</category>"
            f"<description><![CDATA[\n<p>{body}</p>\n<p><small>15 个帖子 - 12 位参与者</small></p>\n"
            f"<p><a href=\"{link}\">阅读完整话题</a></p>\n]]></description><link>{link}</link><pubDate>{pub}</pubDate>"
            f"<guid isPermaLink=\"false\">www.uscardforum.com-topic-{tid}</guid></item>")


def feed(*items: str) -> bytes:
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\" ?><rss version=\"2.0\" xmlns:dc=\"http://purl.org/dc/elements/1.1/\">"
            "<channel><title>美卡论坛 - 使用stubhub标记的话题</title><link>https://www.uscardforum.com/tag/stubhub/3305</link>"
            + "".join(items) + "</channel></rss>").encode("utf-8")


STUBHUB = feed(
    item(546836, "CSR 的stubhub credit 是我用过最难搞的羊毛",
         "Stubhub 貌似现在系统性阻止低买高卖的倒手行为了,结果挂的票根本不公开显示。下半年根本就不让挂了,这$150 的 credit 撸不出什么。",
         "Sat, 14 Nov 2026 20:57:51 +0000"),
    item(512496, "CSR的stubhub credit买什么票最容易转卖掉", "最好$150以下的,世界杯门票好像都超了", "Sun, 14 Jun 2026 23:23:03 +0000"),
    item(526296, "C1 Shopping 30% Cashback for Stubhub", "截图", "Thu, 20 Aug 2026 12:57:33 +0000", cat="败家"),
    item(400001, "CSR stubhub 老帖", "两年前的玩法", "Mon, 01 Jan 2024 00:00:00 +0000"),
    item(400002, "外站转帖 CSR stubhub", "别的站", "Sat, 14 Nov 2026 20:57:51 +0000", host="evil.example"),
)
CSR = feed(item(532370, "确认一下 CSR 年底开卡次年抛时间线", "准备今年 12 月开 CSR,年底三吃", "Tue, 15 Sep 2026 00:00:00 +0000"),
           item(546836, "CSR 的stubhub credit 是我用过最难搞的羊毛", "同一帖在两个标签里", "Sat, 14 Nov 2026 20:57:51 +0000"))
WEB = {"results": [
    {"title": "Credit Card, Mortgage, Banking | Chase.com", "url": "https://www.chase.com/", "content": "Chase online banking"},
    {"title": "How to earn $300 StubHub credits with Chase Sapphire Reserve®",
     "url": "https://www.chase.com/personal/credit-cards/education/rewards-benefits/how-to-use-the-$300-stubhub-credit-with-chase-sapphire-reserve",
     "content": "Learn how Chase Sapphire Reserve cardmembers may be eligible to earn up to $300 in StubHub credits"},
    {"title": "Chase Sapphire Reserve StubHub Credit: $300 Guide (2026)", "url": "https://card-savvy.com/learn/csr-stubhub-credit-guide-2026",
     "content": "The $300 StubHub credit is real, but resale markups and fees can quietly eat the value."},
    {"title": "broken", "url": "http:///go/v1/AY9J4P", "content": "StubHub"}]}


class Net:
    """Fake network: fetch returns bytes / raises by URL (unregistered = 404); search returns results / raises; requests are recorded."""

    def __init__(self, pages: dict | None = None, web=WEB, fail_web: Exception | None = None):
        self.pages, self.web, self.fail_web = pages if pages is not None else {}, web, fail_web
        self.urls, self.queries = [], []

    def fetch(self, url: str) -> bytes:
        self.urls.append(url)
        v = self.pages.get(url)
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise J.W.FeedError("抓取失败:HTTPError: HTTP Error 404: Not Found", "http")
        return v

    def search(self, q: str) -> dict:
        self.queries.append(q)
        if self.fail_web:
            raise self.fail_web
        return self.web


def tag(t: str) -> str:
    return J.TAG_URL.format(t)


class Push:
    def __init__(self, status="succeeded", exc: Exception | None = None):
        self.sent, self.status, self.exc = [], status, exc

    def __call__(self, title, body, rid):
        self.sent.append((title, body, rid))
        if self.exc:
            raise self.exc
        return self.status


def quiet(_m):
    return None


# ---------------------------------------------------------------- search terms / whether to search

def test_terms_from_alex_1123_question():
    # Fails if: generic words like "其他 source" (other source) become search terms (wasting a forum request, DM says "you asked about
    # source") / merchant names rank before specific words /
    # Elsa's rewrite "Chase CSR StubHub credit" and the original question aren't the same question (two jobs, two DMs)
    cat = C.load()
    w = L.terms(Q1123, cat)
    assert w == ["csr", "stubhub", "chase"] and L.merchants(w, cat) == ["chase"]
    assert L.web_query(Q1123, cat) == "chase csr stubhub"
    assert L.same(L.ask_words(Q1123, cat), L.ask_words("Chase CSR StubHub credit", cat))
    assert not L.same(L.ask_words(Q1123, cat), L.ask_words("Amex Cobalt 开卡奖励", cat))
    assert L.terms("Rogers iPhone offer", cat) == ["rogers"] and L.web_query("Rogers iPhone offer", cat) == "rogers iphone offer"


def test_question_words_never_leak_private_bits_or_whole_chinese_sentence():
    # Fails if: emails / card numbers / links / family names enter outbound query words; a pure-Chinese question leaves as a
    # whole sentence or is used whole as a filter (posts mentioning "开户奖励" (sign-up bonus) get dropped)
    cat = C.load()
    q = "帮我看 alex.k@example.com 那张 4111222233334444 的 Amex Cobalt,Sam 说 https://x.example/a?u=me 上有 bonus"
    wq = L.web_query(q, cat)
    for bad in ("alex", "gmail", "4111", "sam", "x.example", "me"):
        assert bad not in wq.split(), (bad, wq)
    assert wq == "amex cobalt bonus" and L.terms(q, cat) == ["cobalt", "amex"]
    zh = "我老婆想办个开户奖励,现在有什么"
    assert L.terms(zh, cat) == ["开户奖励", "开户"] and L.web_query(zh, cat) == "开户奖励 开户"
    assert L.ask_words(zh, cat) == ["开户奖励", "开户"] and L.same(L.ask_words(zh, cat), L.ask_words("现在有什么开户奖励", cat))
    assert "老婆" not in L.web_query(zh, cat) and L.web_query("我老婆最近怎么样", cat) == ""


GROUPED_LEAKS = ["我 SIN 是 123 456 789,开 TD 户要吗", "SIN:123-456-789", "社保号123.456.789。", "１２３ ４５６ ７８９",
                 "123 - 456 - 789", "123 456 789", "123    456    789", "123\t\t\t\t456\n\n\n\n789",
                 "卡 4111 1111 1111 1111", "4111-1111-1111-1111", "电话 (416) 555-1234", "+1 416 555 1234", "12 34 5678",
                 "前六位 123 456", "11-23 123 456 789", "AB12C345 678 901", "１２３" + chr(0xFF0E) + "４５６" + chr(0xFF0E) + "７８９",
                 "123" + chr(0x3002) + "456" + chr(0x3002) + "789", "+33 6 12.34 56.78", "电话 06 12.34 56.78"]


@pytest.mark.parametrize("bad", GROUPED_LEAKS)
def test_grouped_digits_never_reach_model_or_search(bad):
    # Fails if: scrubbing only catches 4+ consecutive digits, so grouped ID numbers like "123 456 789"
    # / card numbers / phones (separated by spaces / hyphens / dots / full-width / NBSP / pasted runs of spaces) reach the
    # cloud model question (model_question) verbatim;
    # "SIN123 456 789" puts sin123 into web-search words; deleting the 4-digit group first leaves "12 34" (grouping must run
    # before the 4-digit rule, on the whole run);
    # a preceding date (11-23) lets the whole run through; groups split by full-width dots / ideographic full stops aren't
    # grouped; a phone written as "12.34 56.78"
    # slips through as "looks like prices"
    q = J.model_question(bad + " Amex Cobalt 怎么撸")
    assert not any(c.isdigit() for c in q.replace("11-23", "")), q
    assert "Amex Cobalt" in q
    wq = L.web_query("SIN" + bad + " Amex Cobalt", C.load())  # digits glued to letters (SIN123 456 789)
    assert not any(c.isdigit() for c in wq) and "amex cobalt" in wq, wq


def test_grouped_digit_scrub_keeps_dates_prices_and_small_numbers():
    # Fails if: grouping is too broad and deletes dates (11-23), cents prices ($12.99), multipliers (5x), space thousands
    # (1 500 points) or single amounts ($300),
    # or merges adjacent date + price (11-23 12.99 CAD), two prices, two ranges, dash-joined date / price ranges into one
    # run and deletes it,
    # so the model can't understand the question; or grouped digits inside an email are deleted first, splitting it and
    # leaking username / domain (emails / links go first)
    q = J.model_question("Amex Cobalt 11-23 截止,$12.99 月费,5x 积分,1 500 分,$300 返现")
    for s in ("11-23", "$12.99", "5x", "1 500", "$300"):
        assert s in q, (s, q)
    dash = chr(0x2013)
    for s in ("11-23 12.99 CAD", "12.99 15.99", "5-10 20-30", "(1.5) 2.5", "9:30 10:30", "11/23 12/01", "11-23,12.99",
              f"11-23{dash}12-01", f"12.99{dash}15.99 CAD", f"11-23 {dash} 12-01"):
        assert s in J.model_question(f"Rogers {s} 怎么撸"), s
    wq = L.web_query("jdoe.123.456@mail.example 的 Amex Cobalt", C.load())
    assert wq == "amex cobalt", wq
    # removing characters adjacent to a number stops at CJK (never swallow a space-less Chinese sentence)
    z = J.model_question("我的社保号123 456 789请帮我看 Amex Cobalt 开户要吗")
    assert "我的社保号" in z and "请帮我看" in z and not any(c.isdigit() for c in z), z


def test_grouped_scrub_takes_attached_account_letters():
    # Fails if: the grouping step deletes only digits, so account content like ABC / XYZ / QX7H from "ABC1234-5678XYZ" /
    # "CARD:1234-5678:QX7H" (which the whole-word rule would remove)
    # leaves the host (adjacent non-CJK characters, incl. Latin letters like é, are removed too)
    cat = C.load()
    for bad in ("ABC1234-5678XYZ", "acct#12-345-678ZZ", "SIN123 456 789QQ", "ABC-1234-5678-XYZ", "e.g.123 456 789",
                "CARD:1234-5678:QX7H", "ID(123)456-789/QX", "Réf123-456-789", "123-456-789Qé"):
        q = J.model_question(f"{bad} 的 Amex Cobalt")
        assert q == "的 Amex Cobalt", (bad, q)
        assert L.web_query(f"{bad} 的 Amex Cobalt", cat) == "amex cobalt", bad


CUT_TAILS = ["SIN 123 456 789", "4111 1111 1111 1111", "jdoe.k@mail.example", "https://x.example/a?u=me", "AB12C345 678 901",
             "jdoe@école.example", "jdoe@例子.公司"]


@pytest.mark.parametrize("tail", CUT_TAILS)
@pytest.mark.parametrize("cut", range(1, 20))
def test_truncation_never_leaves_half_a_number_or_address(tail, cut):
    # Fails if: cutting to QUERY_MAX before scrubbing leaves "123 45" (5 digits) of a "123 456 789" crossing the cut in the
    # model prompt;
    # emails / links whose TLD was cut aren't recognised and the username enters query words; "AB12C345 67" cut back only to
    # AB12C; cutting at é / a Chinese domain leaves "jdoe@é".
    # the stored question (new_record) must be cut at a safe point too
    pad = "Amex Cobalt 开卡奖励怎么撸 " + "啊" * L.QUERY_MAX
    q = pad[:L.QUERY_MAX - cut] + tail + " 后面还有字" * 4
    assert len(q) > L.QUERY_MAX
    for out in (J.model_question(q), L._scrub(q), J.model_question(L.new_record(q, C.load(), actor="alex", now=NOW)["query"])):
        assert "Amex Cobalt" in out
        left = re.findall(r"[A-Za-z0-9@À-ɏ]", re.sub(r"Amex|Cobalt|SIN", "", out))  # only the complete word "SIN" may remain at the cut
        assert not left and not any(c.isdigit() for c in out), (out[-30:], left)


def test_cut_keeps_whole_word_at_boundary_and_connector_cuts_safely(kb, tmp_path):
    # Fails if: char 200 falling exactly on a space (complete word) still deletes "StubHub", losing the distinguishing word;
    # the deals.search
    # connector cutting [:200] itself before live sees exactly 200 chars and can't tell it was cut, so "123 45" enters the
    # record and then the model prompt
    head = "Amex Cobalt " + "啊" * L.QUERY_MAX
    assert L.cut(head[:L.QUERY_MAX - 7] + "StubHub credit").endswith("StubHub")
    assert L.cut(head[:L.QUERY_MAX - 7] + "StubHubX credit").endswith("啊")
    q = "Amex Cobalt 开卡奖励现在怎么撸 " + "啊" * (L.QUERY_MAX - 33) + " SIN 123 456 789 后面"  # char 200 falls inside "123 45|6"
    st = L.Store(tmp_path / "live")
    res = CD.search({"query": q}, Ctx(), kb=kb, now=NOW, spawn=Spawn(), store=st)
    rec = st.load(res["live"]["job"])
    assert rec["query"].startswith("Amex Cobalt") and not any(c.isdigit() for c in J.model_question(rec["query"])), rec["query"][-20:]


def test_wanted_only_when_kb_did_not_answer():
    # Fails if: searching although the KB has a matching valid entry (extra nagging) / not searching when all expired or no
    # valid entry mentions the ask (just "not recorded" again) / drill-downs search /
    # judging by the KB ranking's match (a sign-up entry mentioning credit card would block a "StubHub credit" search)
    cat = C.load()
    q = "Chase StubHub credit"
    assert L.wanted({"routed": "index", "offers": [], "inactive": []}, q, cat)
    assert L.wanted({"routed": "none", "offers": [], "inactive": []}, q, cat)
    assert L.wanted({"routed": "node", "offers": [], "inactive": [{"ref": "O1"}]}, q, cat)
    other = {"ref": "O2", "title": "Sapphire Preferred 开卡 75k", "conditions": "credit card 3 个月消费 $5000", "match": True}
    assert L.wanted({"routed": "node", "terms": ["stubhub", "credit"], "offers": [other]}, q, cat)
    hit = {"ref": "O3", "title": "CSR StubHub 报销 $150", "match": True}
    assert not L.wanted({"routed": "node", "terms": ["stubhub"], "offers": [other, hit]}, q, cat)
    assert not L.wanted({"routed": "node", "offers": [other]}, "Chase 开卡", cat)  # merchant-only question: a valid entry for it counts as answered
    assert not L.wanted({"routed": "offer", "offers": [], "inactive": [{"ref": "O1"}], "detail": {"ref": "O1"}}, "O1", cat)
    assert not L.wanted({"routed": "node", "offers": []}, "", cat)


# ---------------------------------------------------------------- dedup records

def rec(store, words, status, *, started, finished=None, push="", leads=0, claimed=None):
    job = f"{L.key_of(words)}-{int(started.timestamp())}"
    store.save({"job": job, "status": status, "ask": words, "terms": words, "started_at": started.isoformat(), "push": push,
                "leads_n": leads, **({"finished_at": finished.isoformat()} if finished else {}),
                **({"claimed_at": claimed.isoformat()} if claimed else {})})
    return job


def test_decide_dedupes_same_question(tmp_path):
    # Fails if: starts another while one is searching / searches again within 6 hours of a delivered DM / a failed (dry-run)
    # DM counts as searched / a dead running job blocks forever /
    # can't search again 10 minutes after all sources failed / an unknown DM outcome (unknown / pushed but unrecorded) is
    # claimed as sent, or pushed again right away /
    # setsid returned 0 but the job never started (unclaimed) blocks for 15 minutes
    w = ["csr", "stubhub", "chase"]
    st = L.Store(tmp_path / "a")
    assert L.decide(st.all(), w, NOW) == ("new", None)
    rec(st, w, "running", started=NOW - timedelta(minutes=3), claimed=NOW - timedelta(minutes=3))
    assert L.decide(st.all(), ["csr", "stubhub"], NOW)[0] == "running"
    assert L.decide(st.all(), w, NOW + timedelta(seconds=L.RUNNING_MAX_S + 60))[0] == "new"  # claimed and running past RUNNING_MAX_S = dead
    st1 = L.Store(tmp_path / "a1")
    rec(st1, w, "running", started=NOW - timedelta(seconds=30))
    assert L.decide(st1.all(), w, NOW)[0] == "running"  # just started, not yet claimed: wait
    assert L.decide(st1.all(), w, NOW + timedelta(minutes=2))[0] == "new"  # unclaimed after 90 s = never started
    st2 = L.Store(tmp_path / "b")
    rec(st2, w, "done", started=NOW - timedelta(hours=1), finished=NOW - timedelta(minutes=50), push="succeeded", leads=4)
    assert L.decide(st2.all(), w, NOW)[0] == "done" and L.decide(st2.all(), w, NOW + timedelta(hours=6))[0] == "new"
    st3 = L.Store(tmp_path / "c")
    rec(st3, w, "done", started=NOW - timedelta(minutes=5), finished=NOW - timedelta(minutes=4), push="failed", leads=4)
    assert L.decide(st3.all(), w, NOW)[0] == "new"
    st4 = L.Store(tmp_path / "d")
    rec(st4, w, "failed", started=NOW - timedelta(minutes=5), finished=NOW - timedelta(minutes=4), push="succeeded")
    assert L.decide(st4.all(), w, NOW)[0] == "failed" and L.decide(st4.all(), w, NOW + timedelta(minutes=10))[0] == "new"
    st5 = L.Store(tmp_path / "e")
    rec(st5, w, "pushing", started=NOW - timedelta(minutes=2), claimed=NOW - timedelta(minutes=2))
    late = NOW + timedelta(seconds=L.RUNNING_MAX_S)                 # died halfway through pushing: after the full run there is still UNSURE_TTL_S of saying "delivery not confirmed"
    assert L.decide(st5.all(), w, NOW)[0] == "running" and L.decide(st5.all(), w, late)[0] == "unsure"
    assert L.decide(st5.all(), w, late + timedelta(seconds=L.UNSURE_TTL_S))[0] == "new"
    st6 = L.Store(tmp_path / "f")
    rec(st6, w, "done", started=NOW - timedelta(minutes=5), finished=NOW - timedelta(minutes=4), push="unknown", leads=3)
    assert L.decide(st6.all(), w, NOW)[0] == "unsure" and L.decide(st6.all(), w, NOW + timedelta(minutes=40))[0] == "new"
    assert not L.same(L.ask_words("Rogers iPhone offer", C.load()), L.ask_words("Rogers BYOD offer", C.load()))
    assert not L.same(["chase", "csr", "stubhub"], ["chase", "csr", "dining"])


def test_start_only_for_alex_face_to_face_once_and_reports_spawn_failure(tmp_path):
    # Fails if: a family member's question starts one (results are DMed to the owner) / public MCP, HA and other side
    # lookups start one / two lookups in one turn start two jobs /
    # a failed start pretends to be searching / a failed start's record blocks the next ask
    res = {"routed": "index", "offers": [], "inactive": [], "nodes": []}
    st, sp = L.Store(tmp_path / "live"), Spawn()
    assert L.start(Q1123, res, actor="sam", principal="feishu:ou_sam", now=NOW, store=st, spawn=sp) is None
    for p in ("mcp:grok", "ha_user:f3332f", "feishu_system:on_x", ""):
        assert L.start(Q1123, res, actor="alex", principal=p, now=NOW, store=st, spawn=sp) is None
    assert sp.jobs == []
    v = L.start(Q1123, res, actor="alex", principal="feishu:ou_alex", now=NOW, store=st, spawn=sp)
    assert v["state"] == "started" and sp.jobs == [v["job"]]
    r = st.load(v["job"])
    # "的报销" (... credit) is recognised as a group via the slang table and added to search words (conclusion
    # "你问的 chase csr stubhub 报销" = you asked about chase csr stubhub credit)
    assert r["status"] == "running" and r["terms"] == ["csr", "stubhub", "chase", "报销"] and r["merchants"] == ["chase"]
    assert r["query"] == Q1123 and [g["en"][0] for g in r["groups"] if g.get("own")] == ["csr", "stubhub"]
    assert r["web"] == "chase csr stubhub" and not r.get("claimed_at")
    again = L.start("Chase CSR StubHub credit 怎么撸", res, actor="alex", principal="cli:alex", now=NOW + timedelta(seconds=20), store=st,
                    spawn=sp)
    assert again["state"] == "running" and len(sp.jobs) == 1
    st2, bad = L.Store(tmp_path / "x"), Spawn(OSError("setsid 退出码 1"))
    err = L.start(Q1123, res, actor="alex", principal="cli:alex", now=NOW, store=st2, spawn=bad)
    # not started still names sources per the table - live sources get "实时搜没启动成" (live search failed to start), unconnected ones their table reason
    assert err["state"] == "error" and "美卡论坛(实时搜没启动成)" in err["coverage"]["missed"]
    assert "小红书(小号还没登录)" in err["coverage"]["missed"] and err["coverage"]["did"] == ["撸毛知识库", "撸毛方法库"]
    assert r["qtype"] == "method" and r["kb"]["valid_n"] == 0  # original question is "how to"; KB results go into the record as background
    assert [r["status"] for r in st2.all()] == ["error"]
    assert L.start(Q1123, res, actor="alex", principal="cli:alex", now=NOW + timedelta(seconds=5), store=st2,
                   spawn=Spawn())["state"] == "started"
    assert L.start("", res, actor="alex", principal="cli:alex", now=NOW, store=st, spawn=sp) is None


def test_claim_lets_only_one_worker_run(tmp_path):
    # Fails if: two processes claim the same job (both search, the later overwrites a delivered result) / non-running records
    # are claimed
    st = L.Store(tmp_path / "live")
    job = rec(st, ["csr"], "running", started=NOW)
    assert L.claim(st, job, NOW, 11)["pid"] == 11
    assert L.claim(st, job, NOW, 12) is None and st.load(job)["pid"] == 11
    done = rec(st, ["dining"], "done", started=NOW, finished=NOW, push="succeeded")
    assert L.claim(st, done, NOW, 13) is None


# ---------------------------------------------------------------- via the executor: empty KB / all expired / matching entry exists

def _exec(monkeypatch, kb, sp, tmp_path):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    monkeypatch.setattr(L, "default_starter", lambda: sp)
    return Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)


def _answer_ok(res: dict, question: str) -> None:
    ans = res["answer"]
    why = G.problem(ans, G.ctx_of(res, question))
    assert why is None, (ans, why)
    assert plainout.problem(ans, family=True) is None, (ans, plainout.problem(ans, family=True))


def test_empty_kb_starts_live_search_and_says_so(kb, monkeypatch, tmp_path):
    # Fails if (replay): with an empty KB only "nothing recorded... not guessing" is replied, no search / the reply fails the
    # deals exit gate or plain-language gate / asking again starts another job
    sp = Spawn()
    ex = _exec(monkeypatch, kb, sp, tmp_path)
    out = ex.execute("deals.search", {"query": Q1123}, principal_kind="cli", principal_id="alex")
    res = out.receipt.result
    assert out.status == "succeeded" and res["live"]["state"] == "started" and len(sp.jobs) == 1
    assert "没有收录" in res["answer"] and "实时搜" in res["answer"] and "私信你" in res["answer"]
    _answer_ok(res, Q1123)
    again = ex.execute("deals.search", {"query": "Chase CSR StubHub credit 怎么撸"}, principal_kind="cli",
                       principal_id="alex").receipt.result
    assert again["live"]["state"] == "running" and len(sp.jobs) == 1 and "还在跑" in again["answer"]
    _answer_ok(again, "Chase CSR StubHub credit 怎么撸")


def test_all_expired_starts_live_search_and_keeps_expired_lines(kb, monkeypatch, tmp_path):
    # Fails if: with only expired entries, only those are listed (no search for new ones) / the expired line no longer says
    # expired / the reply fails the exit gate
    kb.put(offer(title="CSR StubHub 报销 $150", reward="$150 报销", end_day="2026-06-30"), src(at=NOW - 200 * D), now=NOW - 190 * D)
    sp = Spawn()
    ex = _exec(monkeypatch, kb, sp, tmp_path)
    res = ex.execute("deals.search", {"query": "Chase CSR StubHub credit"}, principal_kind="cli", principal_id="alex").receipt.result
    assert res["offers"] == [] and res["inactive"] and res["live"]["state"] == "started" and len(sp.jobs) == 1
    assert "已过期" in res["answer"] and "实时搜" in res["answer"]
    _answer_ok(res, "Chase CSR StubHub credit")


def test_valid_but_unrelated_offers_still_search(kb, monkeypatch, tmp_path):
    # Fails if: another valid Chase offer in the KB prevents a search (the ask is about the StubHub credit) / listed valid
    # entries lose their deadline
    kb.put(offer(), src(), now=NOW)
    sp = Spawn()
    ex = _exec(monkeypatch, kb, sp, tmp_path)
    res = ex.execute("deals.search", {"query": "Chase CSR StubHub credit"}, principal_kind="cli", principal_id="alex").receipt.result
    assert res["offers"] and res["live"]["state"] == "started"
    assert "截止 11月30日" in res["answer"] and "实时搜" in res["answer"]
    _answer_ok(res, "Chase CSR StubHub credit")


def test_matching_valid_offer_answers_from_kb_without_search(kb, monkeypatch, tmp_path):
    # Fails if: a live search starts despite a matching valid entry; drill-downs start one
    o = kb.put(offer(title="CSR StubHub 报销 $150", reward="$150 报销", end_day="2026-12-31"), src(), now=NOW)["offer"]
    sp = Spawn()
    ex = _exec(monkeypatch, kb, sp, tmp_path)
    res = ex.execute("deals.search", {"query": "Chase CSR StubHub credit"}, principal_kind="cli", principal_id="alex").receipt.result
    assert "live" not in res and sp.jobs == [] and "实时搜" not in res["answer"]
    d = ex.execute("deals.search", {"offer": f"O{o['id']}"}, principal_kind="cli", principal_id="alex").receipt.result
    assert "live" not in d and sp.jobs == []


def test_live_failure_never_breaks_the_kb_answer(kb):
    # Fails if: an unwritable state dir / lock error fails the whole lookup (one failing part must not sink the rest) /
    # pretends to be searching; a family member's question starts nothing and the reply is unchanged
    class Boom(L.Store):
        def lock(self):
            raise OSError("只读文件系统")
    res = CD.search({"query": Q1123}, Ctx(), kb=kb, now=NOW, spawn=Spawn(), store=Boom())
    assert res["live"]["state"] == "error" and "没启动成" in res["answer"] and "小红书(小号还没登录)" in res["answer"]
    assert [s["name"] for s in res["sources"]][:3] == ["撸毛知识库", "撸毛方法库", "美卡论坛"] and res["qtype"] == "method"
    _answer_ok(res, Q1123)
    t = CD.search({"query": Q1123}, Ctx("sam"), kb=kb, now=NOW, spawn=Spawn())
    assert "live" not in t and "实时搜" not in t["answer"]


# ---------------------------------------------------------------- reply wording (every state passes the exit gate)

@pytest.mark.parametrize("live", [{"state": "started"}, {"state": "running", "minutes_ago": 3},
                                  {"state": "done", "minutes_ago": 40, "leads": 4}, {"state": "done", "minutes_ago": 90, "leads": 0},
                                  {"state": "failed", "minutes_ago": 2}, {"state": "error"},
                                  {"state": "unsure", "minutes_ago": 12, "leads": 3}])
@pytest.mark.parametrize("routed", ["index", "none"])
def test_live_answers_pass_gate_in_every_state(live, routed):
    # Fails if: a state's wording contains "有效 / 能办 / 去办" (valid / doable / go do it) and is treated as urging / doesn't say not recorded / fails
    # the plain-language gate / the state isn't stated
    res = {"routed": routed, "today": "2026-11-23", "nodes": [], "offers": [], "inactive": [], "terms": ["stubhub"], "live": live}
    ans = G.render(res)
    assert G.problem(ans, G.ctx_of(res, Q1123)) is None, (ans, G.problem(ans, G.ctx_of(res, Q1123)))
    assert plainout.problem(ans, family=True) is None
    assert G.live_text(live)[1].split(",")[0] in ans
    if live["state"] == "done" and live["leads"]:
        assert "4 条" in ans and "40 分钟前" in ans and "已私信你" in ans


def test_replay_1123_web_reply_blocked_and_fallback_promises_search():
    # Replay: the model's own web-searched reply (offer content without ids) is still blocked (live findings must not be
    # presented as verified); the fallback is no longer just "nothing recorded... not guessing"
    res = {"routed": "index", "today": "2026-11-23", "nodes": [], "offers": [], "inactive": [], "terms": ["stubhub"],
           "live": {"state": "started"}}
    ctx = G.ctx_of(res, Q1123)
    assert G.problem(REPLY1123, ctx) is not None
    fb = G.fallback(ctx)
    assert "实时搜" in fb and "私信你" in fb and G.problem(fb, ctx) is None
    old = G.render({k: v for k, v in res.items() if k != "live"})
    assert "实时搜" not in old  # no live search started (someone else asked / host can't start jobs): unchanged
    assert "⑧" in G.RULES and "live" in G.RULES


# ---------------------------------------------------------------- background job: search / filter / rank / DM / record

def _job(tmp_path, q=Q1123):
    st = L.Store(tmp_path / "live")
    v = L.start(q, {"routed": "index", "offers": [], "inactive": [], "nodes": []}, actor="alex", principal="feishu:ou_alex", now=NOW,
                store=st, spawn=Spawn())
    return st, v["job"]


#: Stored local group posts: posts exist but are unrelated to CSR / StubHub (not stored yet = incomplete, tested separately)
STAR = {"group_id": "00000000000000", "updated": NOW.timestamp(), "topics": [
    {"id": "1", "title": "中信 ihg 限时返场", "link": "https://wx.zsxq.com/group/00000000000000/topic/00000000000000000",
     "published": "2026-11-22T10:00:00.000+0800", "author": "x", "text": "中信 ihg 限时返场"}]}


def _run(st, job, net, push, agent=None, star=STAR):
    """star = stored local group posts (as returned by load_star); None = not stored yet."""
    return J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, agent=agent, load_star=lambda _sid: star,
                     clock=lambda: NOW, sleep=lambda s: None, log=quiet)


def test_job_found_pushes_links_dates_and_records(tmp_path):
    # Fails if: forum tags not read / generic merchant tags read despite two specific words / official site not ranked first
    # / old, off-site or duplicate posts in the DM / DM lacks links and post dates /
    # body fails the plain-language gate (the model rewrite would drop links) / record lacks delivery and counts / request_id
    # not fixed per job
    st, job = _job(tmp_path)
    net = Net({tag("csr"): CSR, tag("stubhub"): STUBHUB})
    push = Push()
    assert _run(st, job, net, push) == 0
    # after the tags, one full-text search (unregistered in the test = 404 = full-text blocked, tags only)
    assert net.urls == [tag("csr"), tag("stubhub"), J.FORUM_SEARCH_URL.format("csr%20stubhub")] and net.queries == ["chase csr stubhub"]
    (title, body, rid), = push.sent
    # card title = summary of the content: what was asked + the outcome (no model wired here = leads not organized yet)
    assert rid == f"deals-live-{job}" and title == "撸毛 · chase csr stubhub 报销:4 条线索,还没整理成做法"
    assert J.W.plain_problem(body) is None, J.W.plain_problem(body)
    flat = " ".join(ln for ln in body.splitlines() if ln.startswith("细节:"))
    assert flat.index("chase.com/personal") < flat.index("topic/546836") < flat.index("topic/512496")
    # posts only about CSR without StubHub / credit (year-end sign-up timeline) or only about StubHub (a C1 cashback post)
    # are unrelated to the ask and never reach the DM
    assert "topic/532370" not in flat and "topic/526296" not in flat
    assert "11月14日发帖" in flat and "topic/512496" in flat and "6月14日发帖" in flat
    assert flat.count("topic/546836") == 1 and "topic/400001" not in flat and "evil.example" not in flat
    assert "https://www.chase.com/)" not in flat and "/go/v1" not in flat  # merchant home pages / broken links are dropped
    assert "结论:你问的 chase csr stubhub" in body and "还没核实" in body and "官方条款" in body
    assert "还没整理出现在最可行的做法" in body and "模型整理还没接上" in body  # no model wired = downgraded version, says it wasn't summarised
    assert "…" not in flat  # never cut mid-sentence
    r = st.load(job)
    assert r["status"] == "done" and r["push"] == "succeeded" and r["leads_n"] == len(r["leads"]) <= J.MAX_LEADS
    assert r["analysis"] is False and r["analysis_why"] == "模型整理还没接上"
    assert L.decide(st.all(), ["csr", "stubhub", "chase"], NOW + timedelta(minutes=30)) == ("done", r)


def test_job_nothing_found_still_tells_him(tmp_path):
    # Fails if: no DM when nothing was found (Elsa promised one) / doesn't say what was searched / the next ask doesn't say
    # "also found nothing"
    st, job = _job(tmp_path)
    net = Net({tag("csr"): feed(item(1, "无关的帖", "别的内容", "Sat, 14 Nov 2026 20:57:51 +0000"))}, web={"results": []})
    push = Push()
    _run(st, job, net, push)
    (_t, body, _r), = push.sent
    assert "没搜到" in body and "美卡论坛(csr 标签,全文搜被挡)" in body and "网上搜索" in body and J.W.plain_problem(body) is None
    r = st.load(job)
    assert r["status"] == "done" and r["leads_n"] == 0
    later = NOW + timedelta(minutes=5)
    view = L._view(*L.decide(st.all(), r["terms"], later), later)
    assert "也没搜到" in G.render({"routed": "index", "offers": [], "inactive": [], "nodes": [], "live": view})


def test_job_all_sources_down_says_so_and_allows_retry(tmp_path):
    # Fails if: a forum challenge page (DOCTYPE) is parsed as a post / all sources failing counts as "nothing found" (it
    # actually failed) / no DM / can't search again after ten minutes
    st, job = _job(tmp_path)
    challenge = b"<!DOCTYPE html><html><body>Just a moment...</body></html>"
    net = Net({tag("csr"): challenge, tag("stubhub"): J.W.FeedError("抓取失败:HTTPError: HTTP Error 403: Forbidden", "http")},
              fail_web=RuntimeError("busy: 429"))
    push = Push()
    _run(st, job, net, push, star=None)
    (_t, body, _r), = push.sent
    assert "没搜成" in body and "过十几分钟再问我" in body and J.W.plain_problem(body) is None
    r = st.load(job)
    assert r["status"] == "failed" and r["sources"]["uscardforum"]["status"] == "failed" and r["sources"]["web"]["status"] == "failed"
    assert "美卡论坛(这次没读成)" in body and "网上搜索(这次没连上)" in body and "HTTP" not in body.splitlines()[1]
    assert L.decide(st.all(), r["terms"], NOW + timedelta(minutes=5))[0] == "failed"
    assert L.decide(st.all(), r["terms"], NOW + timedelta(minutes=11))[0] == "new"


def test_job_missing_tag_is_not_failure_and_push_outcomes(tmp_path):
    # Fails if: a missing forum tag (404) counts as failed / a push exception is re-pushed or recorded failed (unknown is
    # never re-pushed) / a dry-run failure counts as searched /
    # a non-running record runs again
    st, job = _job(tmp_path)
    net = Net({tag("stubhub"): STUBHUB})  # csr tag 404
    _run(st, job, net, Push(exc=TimeoutError("飞书没回话")))
    r = st.load(job)
    assert r["status"] == "done" and r["push"] == "unknown" and r["sources"]["uscardforum"]["missing"] == ["csr"]
    assert _run(st, job, net, Push()) == 1
    st2, job2 = _job(tmp_path / "b")
    _run(st2, job2, net, Push("failed"))
    assert st2.load(job2)["push"] == "failed" and L.decide(st2.all(), ["csr", "stubhub", "chase"], NOW)[0] == "new"


def test_cli_peek_does_not_push_or_record(tmp_path):
    # Fails if: peek also DMs / writes records; run --query runs without creating a record; job ids can form other paths
    st = L.Store(tmp_path / "live")
    net = Net({tag("csr"): CSR, tag("stubhub"): STUBHUB})
    push, lines = Push(), []
    assert J.main(["peek", "--query", Q1123], store=st, fetch=net.fetch, search=net.search, push=push, clock=lambda: NOW,
                  out=lines.append) == 0
    assert push.sent == [] and st.all() == [] and "topic/546836" in lines[0] and "exit check: pass" in lines[0]
    assert "question type: method" in lines[0]
    assert J.main(["run", "--query", Q1123], store=st, fetch=net.fetch, search=net.search, push=push, clock=lambda: NOW,
                  load_star=lambda _sid: None, run_agent_fn=NO_MODEL, out=lines.append) == 0
    # for a "how to" question with every model down only downgraded leads went out -> record failed (can be organized again after 10 minutes; recording done would reuse it for 6 hours)
    assert len(push.sent) == 1 and [r["status"] for r in st.all()] == ["failed"]
    assert J.main(["run", "--job", "../etc/passwd"], store=st, fetch=net.fetch, search=net.search, push=push, out=lines.append) == 1


def test_spawn_is_detached_and_never_real_in_tests(monkeypatch):
    # Fails if: pytest starts real processes by default / not via setsid -f (a Feishu bot restart would kill the job) / the
    # job entry isn't this repo's interpreter
    assert L.default_starter() is None
    job = "0123456789ab-1795445351"
    argv = L.job_argv(job)
    assert argv[0].endswith("bin/gideon-python") and argv[1].endswith("services/deals_kb/live.py") and argv[2:] == ["run", "--job", job]
    seen = {}

    class R:
        returncode = 0

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)
    L.spawn_real(job)
    assert seen["cmd"][:2] == ["setsid", "-f"] and seen["cmd"][2:] == argv and seen["kw"]["stdin"] is subprocess.DEVNULL
    R.returncode = 1
    with pytest.raises(OSError):
        L.spawn_real(job)


def test_store_rejects_bad_job_names_and_skips_corrupt_files(tmp_path):
    # Fails if: job ids can form other paths / one corrupt file fails Elsa's lookup
    st = L.Store(tmp_path / "live")
    with pytest.raises(ValueError):
        st.path("../../x")
    st.root.mkdir(parents=True)
    (st.root / "0123456789ab-1795445351.json").write_text("{坏", encoding="utf-8")
    (st.root / "x.json").write_text(json.dumps({"job": "../x"}), encoding="utf-8")
    assert st.all() == [] and L.decide(st.all(), ["a"], NOW) == ("new", None)


# ---------------------------------------------------------------- regression locks from code review (round 2)

def test_round2_query_scrub_official_dedupe_and_wanted():
    # Fails if: tokens inside uppercase HTTPS:// links leave as words / any suffix like chase.xyz counts as the official site
    # / two benefit questions sharing a card name merge into one /
    # a carrier iPhone question counts as answered by a KB with only BYOD
    cat = C.load()
    wq = L.web_query("HTTPS://Reset.Example/Tok-abc 那个 Amex Cobalt", cat)
    assert wq == "amex cobalt" and "reset" not in wq and "tok-abc" not in wq
    assert not J.official("https://chase.xyz/stubhub", ["chase"]) and J.official("https://www.chase.ca/x", ["chase"])
    a = L.ask_words("Chase Sapphire Reserve Visa StubHub credit", cat)
    b = L.ask_words("Chase Sapphire Reserve Visa DoorDash credit", cat)
    assert not L.same(a, b) and L.same(L.ask_words("CSR StubHub", cat), L.ask_words("Chase CSR StubHub credit", cat))
    byod = {"ref": "O5", "title": "Rogers BYOD 送 $200", "merchant": "Rogers"}
    assert L.wanted({"routed": "node", "offers": [byod]}, "Rogers iPhone offer", cat)
    assert not L.wanted({"routed": "node", "offers": [byod]}, "Rogers BYOD offer", cat)


def test_late_worker_does_not_push_after_takeover(tmp_path):
    # Fails if: an old process past its deadline (a replacement may exist) still DMs
    st, job = _job(tmp_path)
    late = NOW + timedelta(seconds=L.RUNNING_MAX_S + 60)
    ticks = iter([NOW, late, late])
    push = Push()
    net = Net({tag("stubhub"): STUBHUB})
    assert J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, clock=lambda: next(ticks), sleep=lambda s: None,
                     log=quiet) == 1
    assert push.sent == [] and st.load(job)["status"] == "running"


def test_manual_run_same_second_does_not_clobber(tmp_path):
    # Fails if: run --query twice in the same second for the same question overwrites the record, clears the claim, and both
    # processes run
    st = L.Store(tmp_path / "live")
    net, push, lines = Net({tag("stubhub"): STUBHUB}), Push(), []
    args = dict(store=st, fetch=net.fetch, search=net.search, push=push, clock=lambda: NOW, run_agent_fn=NO_MODEL,
                sleep=lambda s: None, out=lines.append)
    assert J.main(["run", "--query", Q1123], **args) == 0
    assert J.main(["run", "--query", Q1123], **args) == 1 and len(push.sent) == 1 and "already exists" in lines[-1]


def test_partial_search_without_leads_is_retryable(tmp_path):
    # Fails if: one tag read, another blocked, web search failed, zero results -> cached as "nothing found" for 6 hours
    st, job = _job(tmp_path)
    empty = feed(item(1, "无关的帖", "别的", "Sat, 14 Nov 2026 20:57:51 +0000"))
    net = Net({tag("csr"): empty, tag("stubhub"): J.W.FeedError("抓取失败:HTTPError: HTTP Error 403: Forbidden", "http")},
              fail_web=RuntimeError("busy"))
    push = Push()
    _run(st, job, net, push)
    r = st.load(job)
    assert r["status"] == "failed" and r["leads_n"] == 0 and "过十几分钟再问我" in push.sent[0][1]
    assert L.decide(st.all(), r["ask"], NOW + timedelta(minutes=11))[0] == "new"


def test_gate_rejects_wrong_progress_claims():
    # Fails if: right after starting, a reply saying "live search done, DM sent" passes just because it contains "实时搜" (live search);
    # a search that found nothing is described as "DM sent with N items"
    base = {"routed": "index", "today": "2026-11-23", "nodes": [], "offers": [], "inactive": [], "terms": ["stubhub"]}
    lie = "结论:撸毛知识库没有收录你问的 offer,实时搜完了。\n发生了什么:搜到的已私信你。\n要你做什么:看私信。"
    assert G.problem(lie, G.ctx_of({**base, "live": {"state": "started"}}, Q1123)) is not None
    assert G.problem(lie, G.ctx_of({**base, "live": {"state": "done", "leads": 0}}, Q1123)) is not None
    assert G.problem(lie, G.ctx_of({**base, "live": {"state": "done", "leads": 2}}, Q1123)) is None


def test_body_has_search_time_and_survives_code_like_words(monkeypatch):
    # Fails if: the body lacks this search's time (the same result hours later is swallowed by the 24-hour same-content push
    # dedup) / a code in the question (ab12cd34ef) enters the conclusion,
    # sending the whole message to the model for rewriting / a lead whose summary fails the gate is dropped entirely (should
    # retry without the summary first)
    now = NOW
    leads = [{"title": "CSR StubHub 用法", "link": "https://www.uscardforum.com/t/topic/9", "excerpt": "摘要里有 XBAD 字样",
              "source": "forum", "published": NOW - D, "category": "信用卡"}]
    real = J.W.plain_problem
    monkeypatch.setattr(J.W, "plain_problem", lambda b: "假的闸:摘要坏" if "XBAD" in b else real(b))
    kept = J.renderable(leads, now)
    assert len(kept) == 1 and kept[0]["excerpt"] == "" and leads[0]["excerpt"]
    monkeypatch.setattr(J.W, "plain_problem", real)
    q = "ab12cd34ef 这个 CSR StubHub 码怎么用"
    rec = {"terms": ["ab12cd34ef", "csr", "stubhub"], "merchants": [], "qtype": "method"}
    tbl = J.table()
    results = {"uscardforum": {"status": "ok", "note": "stubhub 标签"}, "web": {"status": "ok"}, "kb-offer": {"status": "ok"},
               "zsxq-meika101": {"status": "skipped", "why": "本地还没存星球的帖"}}
    title, body, bad, why = J.compose(q, rec, kept, {}, results, tbl, None, "模型整理还没接上", now)
    local = now.astimezone(K.home_tz())  # household time zone (tzdata handles DST), never hard-code -8
    assert f"11月23日 {local:%H:%M}" in body and "ab12cd34ef" not in body.splitlines()[0] and J.W.plain_problem(body) is None
    assert bad is None and why == "模型整理还没接上"


# ---------------------------------------------------------------- regression locks from code review (round 1)

def test_official_only_merchants_own_domain():
    # Fails if: a third party like chase.example.org is marked official and ranked first
    assert J.official("https://www.chase.com/x", ["chase"]) and J.official("https://chase.ca/", ["chase"])
    assert not J.official("https://chase.example.org/x", ["chase"]) and not J.official("https://www.chasebonus.com/", ["chase"])
    assert not J.official("http://[::1", ["chase"])


def test_malformed_links_drop_only_that_item(tmp_path):
    # Fails if: one malformed link (urlparse raises ValueError) aborts the whole job, losing other leads and the DM, with the
    # record stuck in running
    st, job = _job(tmp_path)
    bad_rss = feed(item(546836, "CSR 的stubhub credit 是我用过最难搞的羊毛", "正文", "Sat, 14 Nov 2026 20:57:51 +0000"),
                   "<item><title>CSR stubhub 坏链接</title><link>https://[www.uscardforum.com/t/topic/9</link>"
                   "<pubDate>Sat, 14 Nov 2026 20:57:51 +0000</pubDate></item>")
    web = {"results": [{"title": "StubHub CSR", "url": "http://[::1", "content": "x"}, "不是对象",
                       {"title": "StubHub credit with Chase Sapphire Reserve", "url": "https://www.chase.com/stubhub", "content": "StubHub"}]}
    push = Push()
    assert _run(st, job, Net({tag("csr"): bad_rss}, web=web), push) == 0
    (_t, body, _r), = push.sent
    assert "topic/546836" in body and "chase.com/stubhub" in body and "[::1" not in body
    assert st.load(job)["status"] == "done"


def test_forum_partly_missing_partly_broken_is_not_searched(tmp_path):
    # Fails if: one tag 404 and another blocked records the forum as "searched"; with web search also down it reports
    # "nothing found" and caches 6 hours (it actually failed)
    st, job = _job(tmp_path)
    net = Net({tag("stubhub"): J.W.FeedError("抓取失败:HTTPError: HTTP Error 403: Forbidden", "http")}, fail_web=RuntimeError("busy"))
    push = Push()
    _run(st, job, net, push, star=None)
    r = st.load(job)
    assert r["sources"]["uscardforum"]["status"] == "failed" and r["status"] == "failed" and "没搜成" in push.sent[0][1]


def test_distinct_pages_kept_and_gate_word_domains_dropped():
    # Fails if: posts differing only by query string / path case are deduped as one; items with gate-blocked wording enter
    # the body (sent to model rewrite, links lost).
    # the plain-language gate ignores text inside URLs: an item whose domain contains "codex" passes with its link and is
    # kept; items that can't render a clickable link (space in URL) are still dropped
    words, merch = ["stubhub"], []
    items = [{"title": "StubHub t1", "link": "https://forums.example.com/viewtopic?t=1", "excerpt": "", "source": "web", "published": None},
             {"title": "StubHub t2", "link": "https://forums.example.com/viewtopic?t=2", "excerpt": "", "source": "web", "published": None},
             {"title": "StubHub A", "link": "https://forums.example.com/T/Abc", "excerpt": "", "source": "web", "published": None},
             {"title": "StubHub a", "link": "https://forums.example.com/t/abc#x", "excerpt": "", "source": "web", "published": None}]
    picked = J.pick(items, words, merch, NOW)
    assert len({J._canon(it["link"]) for it in items}) == 4 and len(picked) == 4  # none on the forum, slots go to web pages
    okd = {"title": "StubHub guide", "link": "https://codex-deals.example.com/stubhub", "excerpt": "", "source": "web", "published": None}
    bad = {"title": "StubHub guide 2", "link": "https://deals.example.com/stub hub", "excerpt": "", "source": "web", "published": None}
    assert J.renderable(picked + [okd, bad], NOW) == picked + [okd]


def test_crash_while_searching_still_tells_him(tmp_path, monkeypatch):
    # Fails if: an unexpected error during search leaves the job in running and the promised DM never arrives; one source's
    # bug breaks the others (sources are queried one by one per the table:
    # a forum parser error only marks the forum as failed; web results are still sent)
    st, job = _job(tmp_path)

    class Boom(Net):
        def fetch(self, url):
            raise TypeError("解析器 bug")
    push = Push()
    assert _run(st, job, Boom(), push) == 0
    body = push.sent[0][1]
    r = st.load(job)
    assert r["sources"]["uscardforum"]["status"] == "failed" and "美卡论坛(这次没查成)" in body and "chase.com/personal" in body
    st2, job2 = _job(tmp_path / "b")
    monkeypatch.setattr(J, "pick", lambda *a, **k: 1 / 0)  # a bug in filter / rank itself: DM the whole thing as failed
    push2 = Push()
    assert _run(st2, job2, Net({tag("csr"): CSR}), push2, star=None) == 0
    assert "没搜成" in push2.sent[0][1] and st2.load(job2)["status"] == "failed" and "小红书(小号还没登录)" in push2.sent[0][1]


def test_gate_requires_live_progress_when_search_started():
    # Fails if: with a live search started, a reply saying only "not recorded in the KB" passes - the owner doesn't know it's
    # searching / the DM may never arrive
    res = {"routed": "index", "today": "2026-11-23", "nodes": [], "offers": [], "inactive": [], "terms": ["stubhub"],
           "live": {"state": "started"}}
    ctx = G.ctx_of(res, Q1123)
    old = G.render({k: v for k, v in res.items() if k != "live"})
    assert G.problem(old, ctx) is not None and G.problem(G.render(res), ctx) is None
    assert G.problem(old, G.ctx_of({k: v for k, v in res.items() if k != "live"}, Q1123)) is None


# ---------------------------------------------------------------- truly live search (group full-text / forum full-text / name-aware terms / topic filtering)

#: The owner's original question in the Elsa thread (query of a real live job)
Q1206 = "美卡101星球上 Amex 商白 $200 航空报销绑了西南、怎么反真钱"
NOW1206 = datetime(2026, 12, 6, 17, 0, tzinfo=timezone.utc)
STAR_GID = "00000000000000"


def star_topic(tid: str, text: str, day: str = "2026-11-02") -> dict:
    """Shape of zsxq.item (search topics after zsxq.parse(search=True)); content is invented, structure follows the real API."""
    return {"id": tid, "title": text.split("\n")[0][:60], "link": f"https://wx.zsxq.com/group/{STAR_GID}/topic/{tid}",
            "published": f"{day}T23:28:43.472+0800", "author": "楼主", "text": text, "excerpt": text[:90]}


#: What the group search returns for "西南 / 航空报销 / 商白 / Southwest" (Southwest / airline credit / Amex Business
#: Platinum; real counts: 11, 30 and 21 posts)
STAR_SEARCH = {
    "西南": [star_topic("45500000000000001", "大佬,个白的200航空杂费报销现在还有什么方法吗?西南大法和uatb都挂了对吧?\n西南大法应该还行"),
             star_topic("45500000000000002", "muse帮忙西南航空大法全过程(成功)\n主要是让他查合适航班〔9 张图〕", "2026-10-30"),
             star_topic("45500000000000003", "西南航空,基友票活动", "2026-02-03")],
    "航空报销": [star_topic("45500000000000004", "AMEX Platinum各种报销总结\n航空报销:选定航司后买座位、行李费", "2026-02-24"),
             star_topic("45500000000000001", "大佬,个白的200航空杂费报销现在还有什么方法吗?西南大法和uatb都挂了对吧?")],
    "商白": [star_topic("77777777777777777", "商白开卡奖励 250k 回来了", "2026-11-20")],
    "Southwest": []}


class StarSearch:
    """Fake group search: returns items / raises by term; records (source id, term)."""

    def __init__(self, table=None, fail=None):
        self.table, self.fail, self.calls = STAR_SEARCH if table is None else table, fail or {}, []

    def __call__(self, sid: str, word: str) -> list[dict]:
        self.calls.append((sid, word))
        if word in self.fail:
            raise self.fail[word]
        return self.table.get(word, [])


#: The 3 unrelated items (only touching Amex / credit cards) that the original DM contained
UNRELATED_WEB = {"results": [
    {"title": "ExampleBroker Amex promo: earn $200 cash", "url": "https://forums.redflagdeals.com/examplebroker-amex-1", "content": "Amex card"},
    {"title": "Rogers Amex offer $200 credit", "url": "https://forums.redflagdeals.com/rogers-amex-2", "content": "Amex"},
    {"title": "Southwest airline fee credit with Amex Business Platinum — what still works",
     "url": "https://frequentmiler.com/southwest-amex-airline-credit", "content": "Southwest gift cards no longer trigger the credit"}]}


def _job1206(tmp_path):
    st = L.Store(tmp_path / "live")
    v = L.start(Q1206, {"routed": "index", "offers": [], "inactive": [], "nodes": []}, actor="alex", principal="feishu:ou_alex",
                now=NOW1206, store=st, spawn=Spawn())
    return st, v["job"]


def test_groups_from_alex_1206_question_carry_specific_names():
    # Fails if: a Chinese question reduces to the merchant "amex" (forum searched only by the amex tag, conclusion "you
    # asked about amex", all Amex questions deduped as one) /
    # extraction lacks specific names ("西南" = Southwest) / more than 4 group-search terms or the whole sentence leaves /
    # "西南航空报销" (Southwest airline credit) yields only one group /
    # family names or emails in search words / web search for Chinese questions lacks English spellings
    cat = C.load()
    gs = L.groups(Q1206, cat)
    assert [(g["kind"], L._head(g)) for g in gs] == [("name", "西南"), ("topic", "航空报销"), ("topic", "商白"), ("chunk", "反真钱"),
                                                     ("merchant", "amex")]
    assert "Business Platinum" in gs[2]["en"]  # slang table: "商白" = Amex Business Platinum
    assert L.star_words(gs) == ["西南", "航空报销", "商白", "Southwest"] and L.forum_query(gs) == "西南 航空报销"
    r = L.new_record(Q1206, cat, actor="alex", now=NOW1206)
    assert r["terms"] == ["amex", "西南", "航空报销", "商白"] and r["ask"] == ["amex", "西南", "航空报销", "商白", "反真钱"]
    assert r["web"] == "amex Southwest airline fee credit Business Platinum" and r["groups"] == gs
    assert not L.same(r["ask"], L.ask_words("Amex Cobalt 开卡奖励", cat))
    assert [L._head(g) for g in L.groups("西南航空报销怎么弄", cat)] == ["西南", "航空报销"]
    leak = L.groups("Mia 让我问 jdoe@mail.example 西南 4111111111111111 的报销", cat)
    words = " ".join(w for g in leak for w in g["zh"] + g["en"]).lower()
    assert "mia" not in words and "jdoe" not in words and "4111" not in words and L.star_words(leak)[0] == "西南"
    assert all(len(w) <= 30 for w in L.star_words(gs))


def test_search_table_is_well_formed():
    # Fails if: a broken term table (misspelt kind / no zh-en spellings / single-character zh) is silently skipped and names
    # in the question go unrecognised
    rows = L.search_table()
    assert rows and all(r["kind"] in ("name", "topic") and (r["zh"] or r["en"]) for r in rows)
    raw = __import__("tomllib").loads(L.SEARCH_TABLE.read_text(encoding="utf-8"))["word"]
    assert len(raw) == len(rows) and all(w.get("kind") in ("name", "topic") for w in raw)
    assert any(r["zh"][:1] == ["西南"] and r["en"][:1] == ["Southwest"] and r["kind"] == "name" for r in rows)


def test_relevance_drops_leads_that_only_share_the_merchant():
    # Fails if: posts only touching amex reach the DM (3 unrelated RFD posts once did) / guide posts mentioning only "西南"
    # (Southwest) are dropped
    # (a DP post whose body only says "西南航空大法" = the Southwest trick, steps in images) / posts mentioning only "商白"
    # (Biz Plat) without the airline credit
    # / airline sign-up posts reach the DM
    gs = L.groups(Q1206, C.load())
    assert not L.relevant("ExampleBroker Amex promo: earn $200 cash Amex card", gs)
    assert L.relevant("muse帮忙西南航空大法全过程(成功)", gs)
    assert not L.relevant("商白开卡奖励 250k 回来了", gs)
    assert L.relevant("Amex Business Platinum airline fee credit 怎么用", gs)  # two topics (Biz Plat + airline credit)
    assert L.relevance("西南 航空杂费 商白", gs) == (3, True)
    only_merchant = [{"kind": "merchant", "zh": [], "en": ["rogers"]}]
    assert L.relevant("Rogers 新 offer", only_merchant) and not L.relevant("Bell 新 offer", only_merchant)


def test_job_searches_star_full_history_and_filters_to_the_question(tmp_path):
    # Fails if (acceptance): the group is searched only from stored posts / group terms lack "西南" (Southwest) / two group requests
    # aren't spaced /
    # airline guides found (DP, Q&A) don't reach the DM / unrelated posts (broker / Rogers, Biz Plat sign-up) do / the source
    # line doesn't say "all posts searched live" /
    # the same post found by two terms appears twice
    st, job = _job1206(tmp_path)
    star, push, sleeps = StarSearch(), Push(), []
    net = Net({}, web=UNRELATED_WEB)
    assert J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, load_star=lambda _sid: STAR, search_star=star,
                     clock=lambda: NOW1206, sleep=sleeps.append, log=quiet) == 0
    assert star.calls == [("zsxq-meika101", w) for w in ("西南", "航空报销", "商白", "Southwest")]
    assert sleeps.count(J.ZSXQ_GAP_S) >= 3
    (_t, body, _r), = push.sent
    flat = " ".join(ln for ln in body.splitlines() if ln.startswith("细节:"))
    assert "topic/45500000000000002" in flat and "topic/45500000000000001" in flat and flat.count("topic/45500000000000001") == 1
    assert "frequentmiler.com" in flat
    assert "examplebroker" not in flat.lower() and "rogers-amex" not in flat and "topic/77777777777777777" not in flat
    assert "topic/1)" not in flat  # the stored local post (IHG) is unrelated
    assert "知识星球美卡101(全部帖子实时搜:西南、航空报销、商白、Southwest)" in body and J.W.plain_problem(body) is None
    r = st.load(job)
    assert r["sources"]["zsxq-meika101"]["status"] == "ok" and r["status"] == "done"
    assert [x["link"] for x in r["leads"] if x["source"] == "zsxq"][:2] == [
        f"https://wx.zsxq.com/group/{STAR_GID}/topic/45500000000000001", f"https://wx.zsxq.com/group/{STAR_GID}/topic/45500000000000002"]


def test_star_refusal_stops_and_falls_back_to_local_as_incomplete(tmp_path):
    # Fails if: an expired credential keeps hitting the group with the next term / an unreachable group search is reported
    # as "all posts checked" / only local posts searched but cached as complete for 6 hours /
    # one failed term still counts as complete
    st, job = _job1206(tmp_path)
    star = StarSearch(fail={"西南": J.ZS.ApiError("HTTP 401:未认证", "auth")})
    push = Push()
    J.run_job(st, job, fetch=Net({}).fetch, search=Net({}, web={"results": []}).search, push=push, load_star=lambda _sid: STAR,
              search_star=star, clock=lambda: NOW1206, sleep=lambda s: None, log=quiet)
    assert star.calls == [("zsxq-meika101", "西南")]
    r = st.load(job)
    assert r["sources"]["zsxq-meika101"]["why"] == "实时搜没连上" and "实时搜没连上,只查了本地存的" in push.sent[0][1]
    assert r["status"] == "failed"
    items, st2 = J.star_live(["西南", "商白"], search=lambda w: (_ for _ in ()).throw(J.ZS.ApiError("x", "http")) if w == "西南" else
                             STAR_SEARCH[w], load=lambda: None, now=NOW1206, sleep=lambda s: None, log=quiet)
    assert st2["status"] == "ok" and st2["why"] == "有的词没搜成" and [i["link"][-17:] for i in items] == ["77777777777777777"]
    gone, st3 = J.star_live(["西南"], search=lambda w: (_ for _ in ()).throw(J.ZS.ApiError("x", "sign")), load=lambda: None,
                            now=NOW1206, sleep=lambda s: None, log=quiet)
    assert gone == [] and st3["status"] == "failed"


FORUM_JSON = json.dumps({"posts": [
    {"id": 1, "topic_id": 512001, "blurb": "西南 航空报销 买 EarlyBird 还能触发", "created_at": "2026-11-30T10:00:00.000Z"},
    {"id": 2, "topic_id": 512001, "blurb": "同一帖第二楼"},
    {"id": 3, "topic_id": 512002, "blurb": "x"}],
    "topics": [{"id": 512001, "title": "2026 商白航空报销西南 DP", "slug": "topic", "created_at": "2026-11-30T10:00:00.000Z"},
               {"id": 512002, "title": "怪 slug", "slug": "../../evil", "created_at": "2026-11-30T10:00:00.000Z"}],
    "grouped_search_result": {"term": "西南 航空报销", "post_ids": [1, 2, 3]}},
    ensure_ascii=False).encode()


def test_forum_full_text_search_after_tags_and_challenge_is_named(tmp_path):
    # Fails if: the forum is searched only by tags / full-text search runs before tags (a challenge taints tags) / full-text
    # result links built from slugs point off-site /
    # several replies of one thread become several items / full-text snippets treated as the author's words / blocked
    # full-text isn't reported, or a permanently blocked full-text makes every search incomplete
    items = J.search_items(FORUM_JSON)
    assert [i["link"] for i in items] == ["https://www.uscardforum.com/t/topic/512001", "https://www.uscardforum.com/t/topic/512002"]
    assert items[0]["op_own"] is False and items[0]["published"] == datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    with pytest.raises(J.W.FeedError):
        J.search_items(b"<!DOCTYPE html><title>Just a moment...</title>")
    st, job = _job1206(tmp_path)
    url = J.FORUM_SEARCH_URL.format("%E8%A5%BF%E5%8D%97%20%E8%88%AA%E7%A9%BA%E6%8A%A5%E9%94%80")
    net = Net({tag("southwest"): feed(), tag("amex"): feed(), url: FORUM_JSON}, web={"results": []})
    push = Push()
    J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, load_star=lambda _sid: STAR, search_star=StarSearch({}),
              clock=lambda: NOW1206, sleep=lambda s: None, log=quiet)
    assert net.urls == [tag("southwest"), tag("amex"), url]  # English of specific names as tags first; full-text last, only once
    body = push.sent[0][1]
    assert "topic/512001" in body and "美卡论坛(southwest、amex 标签,全文搜)" in body
    st2, job2 = _job1206(tmp_path / "b")
    net2 = Net({tag("southwest"): feed(), url: b"<!DOCTYPE html><title>Just a moment...</title>"}, web={"results": []})
    J.run_job(st2, job2, fetch=net2.fetch, search=net2.search, push=Push(), load_star=lambda _sid: STAR, search_star=StarSearch({}),
              clock=lambda: NOW1206, sleep=lambda s: None, log=quiet)
    r2 = st2.load(job2)["sources"]["uscardforum"]
    assert r2["status"] == "ok" and r2["note"].endswith("全文搜被挡") and "why" not in r2
    assert J._with_full({"status": "skipped", "why": "x"}, {"status": "failed", "why": "403"})["status"] == "failed"


def test_production_entry_wires_star_full_text_search(monkeypatch):
    # Fails if: group search is only wired into run_job(search_star=...) but the real entry main() doesn't pass it -> in
    # production only stored posts are searched
    calls = []

    def fake_factory():
        def search(sid, word):
            calls.append((sid, word))
            return []
        return search
    monkeypatch.setattr(J, "real_star_search", fake_factory)
    monkeypatch.setattr(J, "real_extra", lambda log=None: {})
    net, lines = Net({}, web={"results": []}), []
    assert J.main(["peek", "--query", Q1206], fetch=net.fetch, search=net.search, push=Push(), load_star=lambda _sid: None,
                  clock=lambda: NOW1206, sleep=lambda s: None, out=lines.append) == 0
    assert [w for _s, w in calls] == ["西南", "航空报销", "商白", "Southwest"] and "community search: 西南, 航空报销, 商白, Southwest" in lines[0]


def test_real_star_search_uses_registered_group_and_whitelisted_client(monkeypatch):
    # Fails if: the search client isn't built from the registered group id / secret name, bypasses zsxq.search_url (allow-list)
    # or search parsing; disabled sources still search;
    # a refreshed credential isn't written back (as the watcher does)
    made, got = [], []

    class FakeClient:
        def __init__(self, secret):
            made.append(secret)

        def get(self, url):
            got.append(url)
            return J.ZS.Reply(json.dumps({"succeeded": True, "resp_data": {"topics": [
                {"topic_id": 123456, "topic_uid": "123456", "type": "talk", "create_time": "2026-11-02T23:28:43.472+0800",
                 "talk": {"owner": {"name": "x"}, "text": "西南大法"}}]}}).encode(), "sha", None, "newtok")

        def rotate(self, reply):
            got.append("rotate:" + str(reply.new))
            return "ok"
    cfg = {"sources": [{"id": "zsxq-meika101", "kind": "zsxq", "group_id": STAR_GID, "secret": "deals-zsxq.token", "enabled": True},
                       {"id": "zsxq-off", "kind": "zsxq", "group_id": STAR_GID, "enabled": False}]}
    monkeypatch.setattr(J.W, "load_config", lambda: cfg)
    monkeypatch.setattr(J.ZS, "Client", FakeClient)
    search = J.real_star_search()
    items = search("zsxq-meika101", "西南")
    search("zsxq-meika101", "商白")
    assert made == ["deals-zsxq.token"] and got[0] == J.ZS.search_url(STAR_GID, "西南") and got[1] == "rotate:newtok"
    assert items[0]["link"] == f"https://wx.zsxq.com/group/{STAR_GID}/topic/123456"
    for sid in ("zsxq-off", "nope"):
        with pytest.raises(J.ZS.ApiError):
            search(sid, "西南")


# ---------------------------------------------------------------- code review round 1

def test_round1_unknown_chunks_never_leave_and_split_dedupe():
    # Fails if: unrecognised Chinese fragments (could be passwords / private matters) leave as group / forum search terms;
    # fragments not in dedup words, so "商白实体卡" and "商白虚拟卡" (Biz Plat metal / virtual card)
    # are reused as one question for 6 hours
    cat = C.load()
    gs = L.groups("口令青山绿水 西南 怎么弄", cat)
    assert ("chunk", "口令青山绿水") in [(g["kind"], L._head(g)) for g in gs]
    assert "口令青山绿水" not in L.star_words(gs) and "口令青山绿水" not in L.forum_query(gs) and L.star_words(gs)[0] == "西南"
    only_chunk = L.groups("青山绿水那个怎么弄 amex", cat)
    assert L.star_words(only_chunk) == ["amex"] and L.forum_query(only_chunk) == "amex"
    a = L.new_record("Amex 商白实体卡怎么用", cat, actor="alex", now=NOW1206)["ask"]
    b = L.new_record("Amex 商白虚拟卡怎么用", cat, actor="alex", now=NOW1206)["ask"]
    assert not L.same(a, b)


def test_round1_wanted_and_relevance_follow_concepts():
    # Fails if: for an Amex airline-credit validity question any Amex / Biz Plat sign-up entry counts as answered and no live
    # search starts; English full names split into words,
    # so posts only about a card's annual fee pass relevance for "Chase Sapphire Reserve StubHub"
    cat = C.load()
    amex = {"offers": [{"title": "Amex Cobalt 开卡 15k", "reward": "15k MR", "merchant": "Amex"}]}
    biz = {"offers": [{"title": "Amex Business Platinum 开卡 250k", "reward": "250k MR", "merchant": "Amex"}]}
    hit = {"offers": [{"title": "Amex Business Platinum $200 airline fee credit 选西南", "reward": "$200", "merchant": "Amex"}]}
    q = "Amex 商白航空报销还有效吗"
    assert L.wanted(amex, q, cat) and L.wanted(biz, q, cat) and not L.wanted(hit, q, cat)
    gs = L.groups("Chase Sapphire Reserve StubHub credit 怎么撸", cat)
    assert [L._head(g) for g in gs] == ["Chase Sapphire Reserve", "stubhub"]
    assert not L.relevant("Chase Sapphire Reserve annual fee 要涨了", gs)
    assert L.relevant("CSR 的 StubHub credit 怎么用", gs)
    assert L.wanted({"offers": [{"title": "Rogers BYOD", "merchant": "Rogers"}]}, "Rogers iPhone offer", cat)


def test_round1_forum_full_text_shape_dedupe_and_reply_dates():
    # Fails if: a 200 error object counts as "searched, nothing found" (cached 6 hours) / all tags 404 + full-text blocked
    # recorded as checked / /t/topic/<id> and
    # /t/<slug>/<id> of one topic take two slots / new replies in old threads are filtered out by the 400-day post date /
    # full-text snippets are presented as the opening post in the prompt
    for bad in (b'{"errors": ["rate limited"]}', b'{"posts": []}', b'[]'):
        with pytest.raises(J.W.FeedError):
            J.search_items(bad)
    assert J.search_items(b'{"posts": [], "grouped_search_result": {}}') == []
    st = J._with_full(J._forum_result({"status": "ok", "tags": [], "missing": ["southwest"]}), {"status": "failed", "why": "403"})
    assert st["status"] == "failed"
    assert J._canon("https://www.uscardforum.com/t/topic/512001") == J._canon("https://www.uscardforum.com/t/sw-credit/512001/7")
    assert J._canon("https://example.com/t/topic/1") != J._canon("https://example.com/t/x/1")
    old = json.dumps({"posts": [{"id": 9, "topic_id": 400100, "post_number": 88, "blurb": "西南 航空报销 12 月还能用",
                                 "created_at": "2026-12-01T00:00:00.000Z"}],
                      "topics": [{"id": 400100, "title": "商白航空报销西南大法汇总", "slug": "sw-credit",
                                  "created_at": "2024-01-01T00:00:00.000Z"}], "grouped_search_result": {}}, ensure_ascii=False).encode()
    items = J.search_items(old)
    assert items[0]["blurb_post"] == 88
    gs = L.groups(Q1206, C.load())
    rss = J.tag_items(feed(item(400100, "商白航空报销西南大法汇总", "西南", "Mon, 01 Jan 2024 00:00:00 +0000")))
    picked = J.pick(rss + items, ["西南"], ["amex"], NOW1206, gs)
    assert len(picked) == 1  # both URL forms are one post; old threads are dated by the matching reply and not filtered
    mat = J.A.material(items, {})
    assert "第 88 楼片段" in J.A._lead_text(1, mat[1], NOW1206) and mat[1]["posts"][1][0] == ""


def test_round1_star_token_rotated_even_if_search_page_unparseable(monkeypatch):
    # Fails if: when group search returns succeeded + a new credential but the topic structure is unrecognised (parse
    # raises), the error is raised before writing back and the credential is lost
    rotated = []

    class FakeClient:
        def __init__(self, secret):
            pass

        def get(self, url):
            return J.ZS.Reply(json.dumps({"succeeded": True, "resp_data": {"topics": [{"bad": 1}]}}).encode(), "sha", None, "newtok")

        def rotate(self, reply):
            rotated.append(reply.new)
            return "ok"
    monkeypatch.setattr(J.W, "load_config", lambda: {"sources": [{"id": "zsxq-meika101", "kind": "zsxq", "group_id": STAR_GID}]})
    monkeypatch.setattr(J.ZS, "Client", FakeClient)
    with pytest.raises(J.ZS.ApiError):
        J.real_star_search()("zsxq-meika101", "西南")
    assert rotated == ["newtok"]


# ---------------------------------------------------------------- code review round 2

def test_round2_forum_json_surrogates_and_unlinkable_posts():
    # Fails if: lone surrogates in full-text titles / snippets (\ud800 is legal JSON) enter the record, writing UTF-8 raises
    # and the job hangs in running;
    # hits that match no topic structure (redesign) count as "searched, nothing found"
    raw = (b'{"posts": [{"id": 1, "topic_id": 7, "post_number": 3, "blurb": "\\ud800x \\u0007y"}],'
           b' "topics": [{"id": 7, "title": "\\ud800\\u897f\\u5357", "slug": "topic"}], "grouped_search_result": {}}')
    it, = J.search_items(raw)
    assert it["title"] == "西南" and "\ud800" not in it["excerpt"] and "\x07" not in it["excerpt"]
    (it["title"] + it["excerpt"]).encode("utf-8")
    with pytest.raises(J.W.FeedError):
        J.search_items(b'{"posts": [{"id": 1, "topic_id": 7}], "grouped_search_result": {}}')


def test_round2_overlapping_catalog_words_are_one_concept_and_chunks_do_not_count():
    # Fails if: "转网" inside "携号转网" (switch carrier / port number) is recognised as a second required concept and
    # "Rogers 转网送月费" (Rogers: switch and get a free month) is dropped; for "商白实体卡" (Biz Plat metal card),
    # other cards' posts saying only "实体卡" (metal card; fragment hit) make the count and reach the DM
    cat = C.load()
    table = [{"kind": "topic", "zh": ["携号转网"], "en": []}, {"kind": "topic", "zh": ["转网"], "en": []}]
    gs = L.groups("Rogers 携号转网 有什么 offer", cat, table=table, glossary=[])
    assert [L._head(g) for g in gs if g["kind"] == "topic"] == ["携号转网"]
    overlap = L.groups("西南航空报销怎么弄", cat)
    assert [L._head(g) for g in overlap] == ["西南", "航空报销"]  # overlapping (not contained) groups are both recognised
    gs2 = L.groups("Amex 商白实体卡怎么弄", cat)
    assert ("chunk", "实体卡") in [(g["kind"], L._head(g)) for g in gs2]
    assert not L.relevant("Chase 的实体卡到了", gs2) and L.relevant("商白实体卡到了", gs2)
    only_chunks = L.groups("青山绿水那个怎么弄", cat)
    assert L.relevant("青山绿水", only_chunks) and not L.relevant("别的", only_chunks)


def test_round2_wanted_named_only_offer_does_not_stop_search():
    # Fails if: one KB entry about an airline sign-up bonus blocks the live search for an airline-credit question (the
    # specific-name pass for lead filtering used as a stop condition)
    cat = C.load()
    sw = {"offers": [{"title": "Southwest 开卡 50k", "reward": "50k 里程", "merchant": "Chase"}]}
    q = "Amex 商白航空报销选西南还有效吗"
    assert L.wanted(sw, q, cat)
    gs = L.groups(q, cat)
    assert L.relevant("Southwest 开卡 50k", gs) and not L.relevant("Southwest 开卡 50k", gs, strict=True)


def test_round2_duplicate_topic_keeps_the_better_hit_and_its_snippet():
    # Fails if: whichever copy (tag RSS) arrives first is kept, losing the more relevant full-text reply and its date; after
    # reading the full thread the matched reply isn't among the latest,
    # so the model can't see the evidence that selected the post (or quotes it as the author's words)
    gs = L.groups(Q1206, C.load())
    rss = J.tag_items(feed(item(400100, "西南 汇总", "西南", "Mon, 01 Jun 2026 00:00:00 +0000")))
    full = J.search_items(json.dumps({"posts": [{"id": 9, "topic_id": 400100, "post_number": 88,
                                                 "blurb": "商白 西南 航空杂费 12 月还能用", "created_at": "2026-12-01T00:00:00.000Z"}],
                                      "topics": [{"id": 400100, "title": "西南 汇总", "slug": "x",
                                                  "created_at": "2026-06-01T00:00:00.000Z"}],
                                      "grouped_search_result": {}}, ensure_ascii=False).encode())
    picked, = J.pick(rss + full, ["西南"], ["amex"], NOW1206, gs)
    assert picked["blurb_post"] == 88 and picked["active"] is not None
    th = {"op": "主楼", "op_own": "主楼", "op_author": "a", "posts": [{"n": 200, "text": "最新", "own": "最新", "author": "b", "at": ""}]}
    mat = J.A.material([picked], {1: th})
    assert mat[1]["posts"][88] == ("", picked["excerpt"])
    assert "#88 论坛全文搜命中的这一楼片段" in J.A._lead_text(1, mat[1], NOW1206)
    dp = {"ref": 1, "post": 88, "quote": "商白 西南 航空杂费 12 月还能用", "path": "z"}
    assert "不是〔1〕#88 作者自己的原话" in (J.A._dp(dp, mat, "success") or "")  # snippet must not be treated as the DP author's words


def test_round2_star_rotate_failure_is_logged(monkeypatch, capsys):
    # Fails if: no record at all when the group issued a new credential and writing it back / reading it back failed (login
    # could be lost unnoticed)
    class FakeClient:
        def __init__(self, secret):
            pass

        def get(self, url):
            return J.ZS.Reply(json.dumps({"succeeded": True, "resp_data": {"topics": []}}).encode(), "sha", None, "newtok")

        def rotate(self, reply):
            return "failed:SecretError"
    monkeypatch.setattr(J.W, "load_config", lambda: {"sources": [{"id": "zsxq-meika101", "kind": "zsxq", "group_id": STAR_GID}]})
    monkeypatch.setattr(J.ZS, "Client", FakeClient)
    assert J.real_star_search()("zsxq-meika101", "西南") == []
    assert "writing them to the secret store failed (failed:SecretError)" in capsys.readouterr().out
