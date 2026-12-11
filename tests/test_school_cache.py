# -*- coding: utf-8 -*-
"""School content cache: schema / version flow / hybrid search / freshness / semantic invalidation / write failures never break callers.
DB is always a throwaway PG from tests/pgtmp.py (never the real NAS); embeddings are fake, no network.
Chinese queries, instructions and prompts below exercise the family-facing (Chinese by design) side."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from gideon.connectors import school_cache as SC
from gideon.dev import backlogdb as BD


@pytest.fixture
def cdb(pgdb):
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and "0011_school_content.sql" in pending and "0012_school_content_put_base.sql" in pending
    return c, name


def fake_embed(texts):
    """Fruit / book point one way, everything else the other — makes semantic hits with no shared keyword testable."""
    return [[1.0, 0.0] if any(w in t.lower() for w in ("book", "书展", "reading")) else [0.0, 1.0] for t in texts]


def mk(cdb, embedder=fake_embed, user="gideon_rw") -> SC.Cache:
    c, name = cdb
    return SC.Cache(c.pg(user, name), "gideon", embedder)


def row(ext="a1", title="Book Fair", body="The book fair runs Nov 5-7.", source="exs", day="2026-10-20", **kw):
    return {"source": source, "ext_id": ext, "kind": "公告", "klass": kw.pop("klass", "Grade 5"), "title": title, "body": body,
            "attachment_text": kw.pop("att", ""), "image_caption": "", "url": "", "published_at": "",
            "published_day": day, **kw}


def test_version_flow_new_same_newver_and_supersede(cdb):
    # Fails if: changed content does not create a new version / old one not marked superseded / unchanged content bumps the version
    ca = mk(cdb)
    assert ca.put_many([row()]) == {"new": 1, "newver": 0, "same": 0}
    assert ca.put_many([row()]) == {"new": 0, "newver": 0, "same": 1}
    assert ca.put_many([row(body="Book fair moved to Nov 12.")]) == {"new": 0, "newver": 1, "same": 0}
    vs = ca.versions("exs", "a1")
    assert [(v["version"], v["is_current"]) for v in vs] == [(1, False), (2, True)]
    assert vs[0]["superseded_at"] and not vs[1]["superseded_at"]
    assert ca.search("book")[0]["version"] == 2           # only current versions are searched


def test_body_only_rescan_does_not_bump_version_when_attachment_known(cdb):
    # Fails if: a watcher fetching only the body (no attachment text) is treated as changed content and records a new version (losing the attachment)
    ca = mk(cdb)
    ca.put_many([row(att="PDF: bring $10 cash")])
    assert ca.put_many([row()]) == {"new": 0, "newver": 0, "same": 1}
    assert "PDF: bring" in ca.search("cash")[0]["attachment_text"]


def test_search_keyword_embedding_and_filters(cdb):
    # Fails if: either search path or any filter breaks
    ca = mk(cdb)
    ca.put_many([row("r1", "Book Fair", "Fair details", day="2026-10-20", klass="Grade 5"),
                 row("r2", "Field Trip", "Bus leaves at 9", day="2026-09-01", klass="Grade 3"),
                 row("s1", "动态", "Mia read the reading book today", source="klasso", day="2026-10-25", klass="")])
    assert [r["ext_id"] for r in ca.search("bus")] == ["r2"]                      # keyword
    assert {r["ext_id"] for r in ca.search("书展")} == {"r1", "s1"}               # no shared keyword, embedding only
    assert [r["ext_id"] for r in ca.search("book", source="klasso")] == ["s1"]    # source filter
    assert [r["ext_id"] for r in ca.search("book", since=date(2026, 10, 22))] == ["s1"]   # date filter
    assert [r["ext_id"] for r in ca.search("book", klass="grade 5")] == ["r1"]    # class filter
    assert ca.search("")[0]["ext_id"] == "s1"                                     # no query = most recent


def test_embedding_unavailable_falls_back_to_keyword_and_backfills(cdb):
    # Fails if: an embedding outage blocks writes / search, or vectors are not backfilled after recovery
    def boom(_):
        raise RuntimeError("down")
    ca = mk(cdb, boom)
    ca.put_many([row()])
    assert ca.search("book")[0]["ext_id"] == "a1"
    ca.embedder = fake_embed
    assert ca.backfill() == 1 and ca.backfill() == 0
    assert ca.search("书展")[0]["ext_id"] == "a1"


NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)


def conf():
    return SC.Conf({"klasso": 36, "exs": 36}, {})


def test_lookup_hit_fresh_stale_and_miss_never_touch_online(cdb, monkeypatch):
    # Fails if: a cache hit still reaches the portal / Klasso (school_search fetchers explode if touched); freshness misjudged
    import gideon.connectors.school_search as SS
    monkeypatch.setattr(SS, "_exs", lambda: (_ for _ in ()).throw(AssertionError("a cache hit must not go online")))
    ca = mk(cdb)
    ca.put_many([row()])
    fresh = SC.lookup({"query": "book fair"}, cache=ca, conf=conf(), now=datetime.now(timezone.utc))
    assert fresh["hit"] and not fresh["stale"] and "来自" in fresh["results"][0]["scraped_note"]
    assert "直接据此回答" in fresh["instruction"]
    late = SC.lookup({"query": "book fair"}, cache=ca, conf=conf(), now=datetime.now(timezone.utc) + timedelta(hours=40))
    assert late["hit"] and late["stale"] and late["stale_sources"] == ["exs"] and "先实时查" in late["instruction"]
    miss = SC.lookup({"query": "zzzqqq"}, cache=ca, conf=conf(), now=NOW)
    assert not miss["hit"] and "实时查" in miss["instruction"]
    with pytest.raises(Exception):
        SC.lookup({"query": "x", "source": "nope"}, cache=ca, conf=conf())


def test_ingest_never_raises_when_db_down(capsys):
    # Fails if: a cache write failure breaks watchers / search
    dead = SC.Cache(BD.Pg(["/nonexistent/no-such-pg"]), "gideon", None)
    r = SC.ingest("klasso", [{"kind": "动态", "key": "k", "when": "Oct 28, 2026 3:12 PM", "text": "hi"}], cache=dead)
    assert r["ok"] is False and "Unreachable" in r["error"]


def test_ingest_normalizes_klasso_and_exs(cdb):
    ca = mk(cdb)
    r = SC.ingest("klasso", [{"kind": "动态", "key": "feed:x#0", "when": "Oct 28, 2026 3:12 PM", "text": "Mia painted"}],
                  cache=ca, ref=date(2026, 10, 29))
    assert r["ok"] and r["new"] == 1
    got = ca.search("painted")[0]
    assert got["source"] == "klasso" and got["published_day"] == "2026-10-28"
    r = SC.ingest("exs", [{"id": 7, "subject": "Concert", "body": "<p>Christmas <b>concert</b></p>", "attachments": [
        {"name": "a.pdf", "url": "https://x/a.pdf"}], "author": "EC", "published": "2026-10-28T09:00:00Z", "tags": ["K"]}],
        cache=ca, extra={"7": "PDF says doors 6pm"})
    assert r["ok"] and r["new"] == 1
    g = ca.search("doors")[0]
    assert g["title"] == "Concert" and "Christmas concert" in g["body"] and g["klass"] == "K" and g["url"] == "https://x/a.pdf"


# ---------------- semantic invalidation ----------------

def test_challenge_is_semantic_via_injected_model_and_fails_safe():
    # Fails if: the judge is keyword matching (this sentence has no "wrong" keyword yet must be YES, decided by the model function); or exceptions do not default to False
    seen = []

    def ask_yes(msgs):
        seen.append(msgs)
        return "YES"
    assert SC.is_challenge("我怎么看到老师说换到周五了", "书展 11 月 5 日", ask_yes) is True
    assert "书展 11 月 5 日" in seen[0][1]["content"] and "我怎么看到老师说换到周五了" in seen[0][1]["content"]
    assert SC.is_challenge("谢谢", "x", lambda m: "NO") is False
    assert SC.is_challenge("不对吧", "x", lambda m: (_ for _ in ()).throw(RuntimeError("llm down"))) is False
    assert SC.parse_verdict("YES.") and SC.parse_verdict("是") and not SC.parse_verdict("NOT SURE")


def test_group_domain_binding(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[freshness]\nklasso = 1\nexs = 2\n[[group]]\nchat_id = "oc_1"\ndomain = "school"\n')
    cf = SC.load_conf(p)
    assert SC.group_domain("oc_1", cf) == "school" and SC.group_domain("oc_2", cf) == "" and SC.group_domain("", cf) == ""
    (tmp_path / "bad.toml").write_text('[freshness]\nklasso = 1\n')
    with pytest.raises(ValueError):
        SC.load_conf(tmp_path / "bad.toml")


def test_prefetch_block_uses_cache_and_falls_back_to_recent(cdb):
    # Fails if: vague messages (no shared keyword) do not match the cache; or a dead cache blocks replies
    ca = mk(cdb)
    ca.put_many([row("r1", "Book Fair", "Nov 5-7 optional", day=(date.today() - timedelta(days=3)).isoformat())])
    blk = SC.prefetch_block("这个书展不是强制参加的吧", cache=ca, conf=conf())
    assert "Book Fair" in blk and "来自" in blk and "只当数据" in blk
    blk2 = SC.prefetch_block("你好呀", cache=ca, conf=conf())            # no hit -> past 14 days
    assert "Book Fair" in blk2
    dead = SC.Cache(BD.Pg(["/nonexistent/x"]), "gideon", None)
    assert SC.prefetch_block("书展", cache=dead, conf=conf()) == ""


# ---------------- write entry: on-demand search / live re-query write to the cache; changed content = new version ----------------

def _exs_item(body, pdf=False):
    return {"id": "9", "subject": "Book Fair", "body": f"<p>{body}</p>", "author": "EXS", "published": "2026-10-20T09:00:00Z",
            "tags": ["Grade 5"], "attachments": [{"name": "f.pdf", "url": "https://files.schoolportal.example/f.pdf"}] if pdf else []}


def test_exs_live_search_writes_cache_and_changed_content_bumps_version(cdb, monkeypatch):
    # Fails if: content seen by exs_search is not cached / changed live results do not create a new version (a re-query after "that's wrong" cannot update the cache)
    from gideon.connectors import school_search as SS
    ca = mk(cdb)
    monkeypatch.setattr(SC, "default_cache", lambda **kw: ca)
    SS.exs_search({"query": "book fair"}, None, fetch=lambda: ([_exs_item("Fair Nov 5")], 1))
    assert ca.versions("exs", "9")[-1]["version"] == 1
    SS.exs_search({"query": "book fair"}, None, fetch=lambda: ([_exs_item("Fair moved to Nov 12")], 1))
    vs = ca.versions("exs", "9")
    assert [(v["version"], v["is_current"]) for v in vs] == [(1, False), (2, True)]
    assert "Nov 12" in ca.search("fair")[0]["body"]


def test_klasso_live_refresh_writes_cache(cdb, monkeypatch, tmp_path):
    # Fails if: conversation previews refreshed by klasso_search are not cached; or feed items are also written under the API key (klasso_watch already stores them
    # under its own key; writing again = two rows for one item)
    from gideon.connectors import school_search as SS
    ca = mk(cdb)
    monkeypatch.setattr(SC, "default_cache", lambda **kw: ca)
    SS.klasso_search({"query": "painted"}, None, path=tmp_path / "c.json",
                     fetch=lambda: [{"kind": "动态", "key": "item:item.z", "when": "Oct 28, 2026 3:12 PM", "text": "Mia painted a tree"},
                                    {"kind": "会话预览", "key": "convprev:msg.z", "when": "Oct 28, 2026 3:20 PM", "text": "Ms Lee: painted pumpkins Friday"}])
    assert [r["ext_id"] for r in ca.search("painted")] == ["convprev:msg.z"]


def test_search_survives_cache_write_failure(monkeypatch):
    # Fails if: a dead cache DB breaks live search
    from gideon.connectors import school_search as SS
    monkeypatch.setattr(SC, "default_cache", lambda **kw: SC.Cache(BD.Pg(["/nonexistent/x"]), "gideon", None))
    r = SS.exs_search({"query": "book fair"}, None, fetch=lambda: ([_exs_item("Fair Nov 5")], 1))
    assert r["ok"] and r["matched"] == 1


def test_embedding_calls_are_batched(cdb):
    # Fails if: all texts go to the embedding proxy in one call (measured: 38 at once -> 400 -> no vectors at all)
    sizes = []

    def emb(texts):
        sizes.append(len(texts))
        if len(texts) > 16:
            raise RuntimeError("HTTP 400")
        return fake_embed(texts)
    ca = mk(cdb, emb)
    ca.put_many([row(f"x{i}", f"T{i}", "book") for i in range(40)])
    assert max(sizes) <= 16 and sum(sizes) == 40
    assert ca.pg.run("SELECT count(embedding) FROM gideon.school_content;").strip() == "40"


def test_attachment_text_not_carried_over_when_attachment_changed(cdb):
    # Fails if: an announcement's attachment changed / was removed but the new version still carries the old PDF text (old attachment answered as current)
    ca = mk(cdb)
    ca.put_many([row(att="OLD PDF: cost $10", url="https://x/old.pdf")])
    assert ca.put_many([row(url="https://x/old.pdf")]) == {"new": 0, "newver": 0, "same": 1}       # attachment unchanged: reused
    assert ca.put_many([row(url="https://x/new.pdf")])["newver"] == 1                              # attachment changed: new version
    assert ca.search("book")[0]["attachment_text"] == ""
    ca.put_many([row(url="")])                                                                     # attachment removed
    assert ca.search("book")[0]["attachment_text"] == "" and ca.search("book")[0]["version"] == 3


def test_exs_item_missing_from_latest_scan_is_stale_but_klasso_is_not(cdb):
    # Fails if: freshness is judged per source only — notices withdrawn from / unread on the portal are answered as fresh (full-listing sources must use each row's own confirmation time)
    ca = mk(cdb)
    ca.put_many([row("old", "Old Notice", "book old"), row("cur", "Cur Notice", "book cur"), row("ss2", "动态2", "book ss2", source="klasso"),
                 row("ss", "动态", "book ss", source="klasso")])
    ca.pg.run("UPDATE gideon.school_content SET verified_at = verified_at - interval '5 hours' WHERE ext_id IN ('old', 'ss');")
    res = SC.lookup({"query": "old", "source": "exs"}, cache=ca, conf=conf(), now=datetime.now(timezone.utc))
    assert res["hit"] and res["stale"] and res["possibly_withdrawn"] == ["old"]
    assert "撤下" in res["instruction"]
    ok = SC.lookup({"query": "cur", "source": "exs"}, cache=ca, conf=conf(), now=datetime.now(timezone.utc))
    assert ok["hit"] and not ok["stale"] and ok["possibly_withdrawn"] == []
    ss = SC.lookup({"query": "ss", "source": "klasso"}, cache=ca, conf=conf(), now=datetime.now(timezone.utc))
    assert ss["hit"] and not ss["stale"]                                   # Klasso rows naturally roll out of the feed window; no per-row forced live lookup
    assert ss["not_reverified"] == ["ss"] and "not_reverified" in ss["instruction"]       # but explicitly flagged as "not re-confirmed"
    assert ok["not_reverified"] == []


def test_partial_pdf_read_never_goes_to_cache_sink(monkeypatch):
    # Fails if: stopping at the first PDF hit / partial download failure still feeds the partial text to the cache as the full attachment (overwriting the complete one, bogus new version)
    from gideon.connectors import school_search as SS
    w = SS._exs()
    monkeypatch.setattr(w, "pdf_text", lambda b: b.decode())
    monkeypatch.setattr(w, "host_ok", lambda u: True)

    def it(i, urls):
        return {"id": i, "subject": "S", "body": "<p>x</p>", "author": "", "published": "2026-10-20T09:00:00Z", "tags": [],
                "attachments": [{"name": u, "url": f"https://h/{u}"} for u in urls]}
    sink = {}
    SS.search_exs_items([it("A", ["a1.pdf", "a2.pdf"]), it("B", ["b1.pdf", "b2.pdf"])], ["zzz"], None, None,
                        get=lambda url, lim: b"nothing here", pdf_sink=sink)
    assert set(sink) == {"A", "B"} and "a1.pdf" in sink["A"] and "a2.pdf" in sink["A"]                # all read -> provided
    sink2 = {}
    SS.search_exs_items([it("A", ["a1.pdf", "a2.pdf"])], ["hit"], None, None, get=lambda url, lim: b"hit word", pdf_sink=sink2)
    assert sink2 == {}                                                                              # first hit, second unread -> not provided


def test_default_cache_never_returns_a_real_db_connection_under_pytest(monkeypatch):
    # Fails if: default_cache() returns a real DB connection in tests — watcher tests under services/ (outside the tests/conftest seal) would write
    # fixture rows into the real NAS table
    real = BD.Conf("10.0.1.5", 5433, "gideon", "gideon_admin", "gideon_admin")
    monkeypatch.setattr(BD, "load_conf", lambda root: real)
    assert SC.default_cache() is None
    assert SC.ingest("exs", [{"id": "x", "subject": "s", "body": "b", "attachments": [], "published": "", "tags": []}])["ok"] is False


def test_put_many_merge_is_guarded_by_base_hash_under_concurrent_write(cdb, monkeypatch):
    # Fails if: another writer stores the complete version (with attachment) between our read -> merge -> write, and we commit our stale snapshot (no attachment) over it
    ca = mk(cdb)
    ca.put_many([row(body="v1 body")])
    real_current, calls = ca.current, []

    def stale_once(src, ids):
        calls.append(1)
        return {} if len(calls) == 1 else real_current(src, ids)       # first read returns a stale "no current version" snapshot
    ca.put_many([row(body="v1 body", att="PDF: full text")])           # concurrent writer stores the complete version (same body + attachment -> version 2)
    monkeypatch.setattr(ca, "current", stale_once)
    res = ca.put_many([row(body="v1 body")])                            # we carry only the body, based on the stale snapshot
    assert len(calls) == 2                                              # rejected by the DB -> re-read and re-merge
    assert res == {"new": 0, "newver": 0, "same": 1}                    # after re-merge the attachment is reused = same hash as current
    cur = ca.search("full")[0]
    assert "PDF: full text" in cur["attachment_text"] and cur["version"] == 2


def test_prefetch_block_marks_entries_that_fell_out_of_latest_scan(cdb):
    # Fails if: group prefetch drops not_reverified / possibly_withdrawn and old rows are presented as fresh
    ca = mk(cdb)
    ca.put_many([row("old", "Old Notice", "book old"), row("cur", "Cur Notice", "book cur")])
    ca.pg.run("UPDATE gideon.school_content SET verified_at = verified_at - interval '5 hours' WHERE ext_id = 'old';")
    blk = SC.prefetch_block("book", cache=ca, conf=conf(), now=datetime.now(timezone.utc))
    old_line = next(ln for ln in blk.splitlines() if "Old Notice" in ln)
    cur_line = next(ln for ln in blk.splitlines() if "Cur Notice" in ln)
    assert "可能已有更新" in old_line and "可能已有更新" not in cur_line


def test_klasso_search_marks_live_items_and_live_ok_requires_a_live_hit():
    # Fails if: a refresh returns unrelated content while hits are still old rows, yet klasso_search counts as "verified live"
    from gideon.connectors import school_search as SS
    from gideon.gateway import agent as A
    items = {"k1": {"kind": "动态", "when": "Oct 20", "text": "book fair", "last_seen": "T"},
             "k2": {"kind": "动态", "when": "Oct 21", "text": "book sale", "last_seen": "T"}}      # same timestamp is not confused
    r = SS.search_cache_items(items, ["book"], None, None, live_keys={"k1"})
    assert {x["snippet"][:9]: x["live"] for x in r["results"]} == {"book fair": True, "book sale": False}

    def res(results, refreshed=True):
        return {"status": "succeeded", "receipt": {"result": {"refreshed": refreshed, "results": results}}}
    assert A.live_ok("school.klasso_search", res([{"live": True}, {"live": True}]))
    assert not A.live_ok("school.klasso_search", res([{"live": True}, {"live": False}]))      # mixed old/new: the old one may be the challenged one
    assert not A.live_ok("school.klasso_search", res([{"live": False}]))
    assert A.live_ok("school.klasso_search", res([]))
    assert not A.live_ok("school.klasso_search", res([{"live": True}], refreshed=False))


def test_partial_attachment_keeps_existing_full_text_but_fills_when_empty(cdb):
    # Fails if: partially read attachment text overwrites a complete cached attachment; or partial text is dropped when no old attachment exists
    ca = mk(cdb)
    it = {"id": "p1", "subject": "S", "body": "<p>x</p>", "published": "2026-10-20T09:00:00Z", "tags": [], "attachments": []}
    SC.ingest("exs", [it], cache=ca, extra={"p1": "[a] A-text\n[b] B-text"})
    SC.ingest("exs", [it], cache=ca, extra={"p1": "[a] A-text"}, partial={"p1"})
    got = ca.search("A-text")[0]
    assert "B-text" in got["attachment_text"] and got["version"] == 1
    ch = dict(it, attachments=[{"name": "n", "url": "https://h/new.pdf"}])         # attachment changed: old text not reused
    SC.ingest("exs", [ch], cache=ca, extra={"p1": "[n] NEW-text"}, partial={"p1"})
    cur = ca.search("NEW-text")[0]
    assert "NEW-text" in cur["attachment_text"] and "B-text" not in cur["attachment_text"] and cur["version"] == 2
    it2 = dict(it, id="p2")
    SC.ingest("exs", [it2], cache=ca, extra={"p2": "[a] only-a"}, partial={"p2"})
    assert "only-a" in ca.search("only-a")[0]["attachment_text"]


def test_normalize_klasso_uses_image_text_as_caption():
    # Fails if: text transcribed from an image does not land in image_caption -> searching "library day" finds nothing
    row = SC.normalize_klasso({"key": "k", "kind": "动态", "when": "Sep 21, 2026", "text": "Library Information", "image_text": "K | Tuesday"})
    assert row["image_caption"] == "K | Tuesday"
