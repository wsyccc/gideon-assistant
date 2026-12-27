# -*- coding: utf-8 -*-
"""Coordinator capabilities: ops + connector for backlog.* / queue.* / dispatch.status, plus plan validation. Fake store
only (file-mode Backlog), no model calls. Chinese strings are user input / bot output (by design)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gideon.connectors import coord as K
from gideon.coord import analyze as AN
from gideon.coord import ops
from gideon.core.executor import BeforeEffectError, ReadbackError
from gideon.dev import backlog as B
from gideon.dev import dispatch as D


@pytest.fixture
def bl(tmp_path):
    return B.Backlog(tmp_path / "repo")


def mk(bl, title, **kw):
    return bl.add(title, kind="feature", priority=kw.pop("priority", "P1"), acceptance=["实测:x"], auto=kw.pop("auto", False), **kw)


def ctx(bl):
    return SimpleNamespace(backlog=bl, actor="alex")


def test_list_groups_by_priority_and_numbers(bl):
    a, b = mk(bl, "A", priority="P0"), mk(bl, "B", priority="P2")
    r = ops.list_items(bl)
    assert r["numbered"] == [a.id, b.id] and "【P0】" in r["text"] and "1. " + a.id in r["text"] and "2. " + b.id in r["text"]


def test_queue_add_sets_auto_appends_and_reads_back(bl):
    a, b = mk(bl, "A"), mk(bl, "B")
    r = ops.queue_add(bl, [a.id, b.id])
    assert r.queued == [a.id, b.id] and D.order_ids() == [a.id, b.id]
    assert bl.get(a.id).auto is True


def test_dispatch_order_waits_for_queue_add_no_lost_update(bl, monkeypatch):
    """While queue_add is mid read-modify-write, another thread runs dispatch order (D.set_order rewrites the whole list).
    Red if set_order skips order.lock (or the two sides use different locks): it lands first, then queue_add overwrites
    it from the stale cur and the whole order is lost."""
    import threading
    import time
    a, b, x, y = mk(bl, "A", auto=True), mk(bl, "B"), mk(bl, "X", auto=True), mk(bl, "Y", auto=True)
    D.set_order([a.id])
    done = threading.Event()
    other = threading.Thread(target=lambda: (D.set_order([x.id, y.id]), done.set()))
    real = bl.transition

    def mid_transition(*args, **kw):            # after reading cur, before writing order.txt: the concurrent dispatch order starts
        other.start()
        time.sleep(0.3)
        assert not done.is_set(), "dispatch order wrote without waiting for queue_add's lock"
        return real(*args, **kw)

    monkeypatch.setattr(bl, "transition", mid_transition)
    ops.queue_add(bl, [b.id])
    other.join(5)
    assert done.is_set()
    assert D.order_ids() == [x.id, y.id]        # serialized result: enqueue first, then full replacement; neither half-applied


def test_set_order_reentrant_and_atomic(bl):
    """set_order while the same thread holds the lock must not self-deadlock (no reentrancy count -> not done in 5s -> red;
    daemon thread so the test process is not held); no temp file left behind (.tmp left -> red)."""
    import threading

    def body():
        with D.order_lock():
            D.set_order(["bl-0000000a"])
            with D.order_lock():
                D.set_order(["bl-0000000b"])

    t = threading.Thread(target=body, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "same-thread reentrant order_lock deadlocked"
    assert D.order_ids() == ["bl-0000000b"]
    assert not [p for p in D.state_dir().iterdir() if p.name.endswith(".tmp")]


def test_queue_insert_after_and_front(bl):
    a, b, c, d = (mk(bl, t) for t in "ABCD")
    ops.queue_add(bl, [a.id, b.id])
    ops.queue_add(bl, [c.id], after=a.id)
    ops.queue_add(bl, [d.id], after=ops.FRONT)
    assert D.order_ids() == [d.id, a.id, c.id, b.id]
    with pytest.raises(ops.CoordError):
        ops.queue_add(bl, [c.id], after="bl-00000000")


def test_queue_add_skips_risky(bl):
    # Red if the risk gate is removed: a public-exposure item gets auto-enqueued
    ok, risky_it = mk(bl, "plain"), mk(bl, "公网暴露一个新入口")
    r = ops.queue_add(bl, [ok.id, risky_it.id])
    assert r.queued == [ok.id] and "授权" in r.skipped[risky_it.id] and D.order_ids() == [ok.id]


def test_queue_add_only_open_checks_status_inside_lock(bl):
    # Red if (bl-e3cf3902 ②): the item turned blocked / doing by the time "do it" on the decision card is tapped, yet queue.add(only_open) still enqueues;
    # or the connector doesn't pass only_open down; old calls without only_open are blocked by mistake
    op, blk, doing = mk(bl, "A"), mk(bl, "B"), mk(bl, "C")
    bl.transition(blk.id, "block", "waiting on someone")
    bl.transition(doing.id, "start", "")
    r = K.queue_add({"ids": f"{op.id} {blk.id} {doing.id}", "only_open": True}, ctx(bl))
    assert r["queued"] == [op.id] and "blocked" in r["skipped"][blk.id] and "doing" in r["skipped"][doing.id]
    assert D.order_ids() == [op.id]
    assert ops.queue_add(bl, [blk.id]).queued == [blk.id]


def test_pause_resume_readback():
    assert ops.queue_pause(True) == {"paused": True} and D.drained()
    assert ops.queue_pause(False) == {"paused": False} and not D.drained()


def test_connector_write_wraps_errors_as_before_effect(bl):
    with pytest.raises(BeforeEffectError):
        K.backlog_drop({"id": "bl-00000000", "text": "x"}, ctx(bl))
    with pytest.raises(BeforeEffectError):
        K.backlog_add({"title": " "}, ctx(bl))


def test_connector_add_note_drop_reopen_with_verify(bl):
    r = K.backlog_add({"title": "new item", "acceptance": "a; 实测:b", "auto": True}, ctx(bl))
    assert K.verify_add({}, r, ctx(bl))[0] and bl.get(r["id"]).auto
    for fn, verb in ((K.backlog_note, "note"), (K.backlog_drop, "drop"), (K.backlog_reopen, "reopen")):
        res = fn({"id": r["id"], "text": "because"}, ctx(bl))
        assert K.verify_transition({}, res, ctx(bl))[0], verb
    assert bl.get(r["id"]).status == "open"


def test_dispatch_status_shape(bl):
    s = ops.dispatch_status(bl)
    assert set(s) >= {"running", "paused", "current", "queue_len", "blocked", "recent"}


def test_capabilities_registered_with_handlers():
    from gideon.config import registry
    reg = registry()
    for cid in ("backlog.list", "backlog.show", "backlog.add", "backlog.note", "backlog.reopen", "backlog.drop",
                "queue.status", "queue.add", "queue.insert_after", "queue.pause", "queue.resume", "dispatch.status"):
        cap = reg.capability(cid)
        assert cap and cap.handler.startswith("gideon.connectors.coord:"), cid
        assert getattr(K, cap.handler.split(":")[1]), cid
        if cap.kind == "write":
            assert cap.verify, cid


def test_parse_plan_validates_model_output():
    p = AN.parse_plan({"conclusion": "c", "proposals": [
        {"title": "good", "acceptance": ["实测:x"], "priority": "P9", "queue": "after:bl-12345678"},
        {"title": "", "acceptance": ["x"]}, {"title": "no acceptance", "acceptance": []}, "junk",
        {"title": "bad position", "acceptance": ["x"], "queue": "whatever"}]})
    assert [x.title for x in p.proposals] == ["good", "bad position"]
    assert p.proposals[0].priority == "P1" and p.proposals[0].queue == "after:bl-12345678" and p.proposals[1].queue == "end"
    assert AN.parse_plan({"conclusion": " "}) is None and AN.parse_plan("x") is None


def test_analyze_uses_strong_chain_and_none_on_failure(bl):
    seen = {}

    def fake_run(task, chain=None, **k):
        seen["chain"] = chain
        return SimpleNamespace(ok=True, data={"conclusion": "because X", "proposals": []})
    plan = AN.analyze("为啥", "ctx", bl, "d", run=fake_run)
    assert seen["chain"] == ("codex", "agy", "claude") and plan.conclusion == "because X"
    assert AN.analyze("为啥", "ctx", bl, "d", run=lambda t, chain=None: SimpleNamespace(ok=False, data=None)) is None


def _state(tmp_path):
    sd = tmp_path / "dispatch"
    (sd / "blocked").mkdir(parents=True)
    (sd / "dispatch.log").write_text("".join(f"line{n}\n" for n in range(100)) + "token=supersecret123 tail-line\n", encoding="utf-8")
    (sd / "tick.log").write_text("[t] tick_started\n", encoding="utf-8")
    return sd


def test_analyze_prompt_carries_prefetched_log_tail_and_item_detail(bl, tmp_path):
    # Red if: analyze stops injecting field_evidence / only hints the model to read it itself (state dir is outside the repo)
    # / does not fetch details of the named item
    sd = _state(tmp_path)
    it = mk(bl, "stuck dispatch item")
    bl.transition(it.id, "block", text="stuck in pre-push waiting for the lock")
    (sd / "history.jsonl").write_text(json.dumps({"item": it.id, "result": "blocked", "detail": "lock wait rc 75"}) + "\n", encoding="utf-8")
    (sd / "blocked" / f"{it.id}.json").write_text(json.dumps({"at": "2026-11-06T01:00", "detail": "pre-push queue timeout"}), encoding="utf-8")
    seen = {}

    def fake_run(task, chain=None, **k):
        seen["prompt"] = task.prompt
        return SimpleNamespace(ok=True, data={"conclusion": "c", "proposals": []})
    AN.analyze(f"为啥 {it.id} 卡住了", "", bl, "派活:在跑", run=fake_run, sd=sd)
    p = seen["prompt"]
    assert "tail-line" in p and "line99" in p and "line50" not in p           # dispatch.log: last 40 lines only
    assert "tick_started" in p
    assert "stuck dispatch item" in p and "stuck in pre-push waiting for the lock" in p and "实测:x" in p   # item details: title / log / acceptance
    assert "lock wait rc 75" in p and "pre-push queue timeout" in p                 # dispatch record + stuck record
    assert "supersecret123" not in p                                    # logs redacted


def test_field_evidence_falls_back_to_current_item_and_reports_missing(bl, tmp_path):
    # Red if: with no named item, the dispatcher's current item is not used / a missing file raises or silently drops the
    # section (it must say the file is missing)
    sd = tmp_path / "dispatch"
    sd.mkdir()
    it = mk(bl, "current item")
    (sd / "current.json").write_text(json.dumps({"item": it.id}), encoding="utf-8")
    ev = AN.field_evidence("为啥派活慢", "", bl, sd=sd)
    assert "current item" in ev
    assert "dispatch.log(末 40 行)】(没有这个文件)" in ev and "tick.log(末 25 行)】(没有这个文件)" in ev
    # named item does not exist: say unreadable, still give the other sections
    ev2 = AN.field_evidence("为啥 bl-00000000 没动", "", bl, sd=sd)
    assert "排期详情 bl-00000000】(读不到" in ev2 and "current item" not in ev2


def test_field_evidence_tail_reads_only_end_of_big_log(bl, tmp_path, monkeypatch):
    # Red if: _tail reads the whole file (large logs) / a partial line at the cut leaks into evidence / global head
    # truncation returns (crowding out the newest logs)
    sd = tmp_path / "dispatch"
    sd.mkdir()
    monkeypatch.setattr(AN, "TAIL_BYTES", 202)                # 202 = cut starts mid-line
    (sd / "dispatch.log").write_text("X" * 5000 + "\n" + "".join(f"L{n:03d}\n" for n in range(60)), encoding="utf-8")
    lines = AN._tail(sd / "dispatch.log", 1000)          # ask for more than was read: a partial line would show
    assert lines[-1] == "L059" and all(x.startswith("L") and len(x) == 4 for x in lines)
    # per-section caps: however long earlier sections are, the newest dispatch.log line survives; long log sections keep the tail
    monkeypatch.setattr(AN, "TICK_CAP", 30)
    (sd / "tick.log").write_text("".join(f"T{n:03d}\n" for n in range(25)), encoding="utf-8")
    ev = AN.field_evidence("为啥", "", bl, sd=sd)
    assert "L059" in ev and "T024" in ev and "T000" not in ev and "…(前面截断)" in ev


def test_field_evidence_scrubs_json_secrets_and_finds_ids_next_to_chinese(bl, tmp_path):
    # Red if: redaction misses JSON-style "token": "..." / item titles are not redacted / GB_RE lacks re.ASCII (ids glued to
    # Chinese text not recognized)
    sd = tmp_path / "dispatch"
    sd.mkdir()
    (sd / "tick.log").write_text('[t] cfg {"api_token": "s3cr3tvalue", "n": 1}\n', encoding="utf-8")
    it = mk(bl, "API password=hunter2abc broken")
    ev = AN.field_evidence(f"为啥{it.id}卡住了", "", bl, sd=sd)
    assert f"排期详情 {it.id}" in ev
    assert "s3cr3tvalue" not in ev and '"api_token": "***"' in ev and "hunter2abc" not in ev
    # Red if: plain-text cookie= / pwd= / JWT not redacted
    (sd / "tick.log").write_text("[t] cookie=sessval123 pwd: pw9876 got eyJhbGciOi.eyJzdWIiOjE.sigsigsig\n", encoding="utf-8")
    ev = AN.field_evidence("为啥", "", bl, sd=sd)
    assert "sessval123" not in ev and "pw9876" not in ev and "eyJzdWIiOjE" not in ev and "cookie=***" in ev
    # Red if: the Cookie header is masked only up to the first semicolon (later cookie values leak to the model)
    (sd / "tick.log").write_text("[t] Cookie: theme=dark; sess_abc=COOKIEVAL9; x=1\n", encoding="utf-8")
    assert "COOKIEVAL9" not in AN.field_evidence("为啥", "", bl, sd=sd)


def test_scrub_long_line_keeps_tail_and_still_masks():
    # Red if: long lines keep only the first 400 chars (mainsession.redact style) -> latest error at the end lost; or truncate
    # before redacting -> a secret at the cut leaks
    line = "token=abcSECRETxyz " + "Y" * 1000 + " FATAL error at line end"
    out = AN.scrub(line)
    assert out.endswith("FATAL error at line end") and "abcSECRETxyz" not in out and len(out) <= AN.LINE_CAP + 5
    # Red if: Authorization: Basic <base64> not fully masked (it would reach the prompt via the kept tail)
    out = AN.scrub("Y" * 600 + " Authorization: Basic dXNlcjpwYXNzd29yZA== ok")
    assert "dXNlcjpwYXNzd29yZA" not in out
    # Red if: header whitespace uses \s across lines, so an empty Cookie header swallows the next diagnostic line
    assert "FATAL connection refused" in AN.scrub("Cookie:\nFATAL connection refused")
    # Red if: credentials in a folded header (leading-whitespace continuation) / a standalone Basic credential are not masked
    out = AN.scrub("Authorization:\n Basic dXNlcjpwYXNzd29yZA==\nFATAL x")
    assert "dXNlcjpwYXNzd29yZA" not in out and "FATAL x" in out
    assert "QWxhZGRpbjpvcGVu" not in AN.scrub("retry with Basic QWxhZGRpbjpvcGVu")
    assert "dTpw" not in AN.scrub("Y" * 500 + " Basic dTpw")                  # Red if: short Basic credential (<8 chars) not masked


def test_tail_masks_folded_header_continuation(tmp_path):
    # Red if: _tail splits before redacting -> folded Cookie continuation values leak to the model
    f = tmp_path / "x.log"
    f.write_text("a\nSet-Cookie: theme=dark;\n  sess_zz=FOLDEDVAL7\nFATAL after\n", encoding="utf-8")
    out = "\n".join(AN._tail(f, 40))
    assert "FOLDEDVAL7" not in out and "FATAL after" in out
    # Red if: a finished header (not ending in ; ,) still swallows the following indented stack trace
    f.write_text("Authorization: Bearer abcdefghijk\n    at handler (srv.js:10)\n", encoding="utf-8")
    out = "\n".join(AN._tail(f, 40))
    assert "at handler (srv.js:10)" in out and "abcdefghijk" not in out
    # Red if: a folded continuation (no punctuation) is not masked when the header value does not end in ; ,
    out = AN.scrub("Cookie: a=1\n b=SECRETB\n  c=SECRETC ERROR boom\n  at handler (srv.js:10)")
    assert "SECRETB" not in out and "SECRETC" not in out and "ERROR boom" in out and "at handler (srv.js:10)" in out
    assert "SECRETTOK" not in AN.scrub("Cookie: a=1\n  SECRETTOK\n  File \"x.py\", line 3")
    # Red if: Authorization / Cookie masking eats the whole line, losing the failure reason on it
    out = AN.scrub("Authorization: Bearer abc:SECRETD failed: 401 Unauthorized")
    assert "SECRETD" not in out and "failed: 401 Unauthorized" in out
    out = AN.scrub('Authorization: Digest username="u", response="SEC RETR" -> ERROR denied')
    assert "RETR" not in out and "ERROR denied" in out
    # Red if: Digest params with spaces around = leak the later response
    out = AN.scrub('Authorization: Digest username = "alice", response = "sec\\"RETQ x" -> ERROR denied')
    assert "RETQ" not in out and "alice" not in out and "ERROR denied" in out
    # Red if: header value ends with = and the continuation starts with a quote -> continuation leaks verbatim
    out = AN.scrub('Authorization: Digest username=\n  "alice", response="RETW"\nFATAL x')
    assert "alice" not in out and "RETW" not in out and "FATAL x" in out
    # Red if: a Cookie value outside token grammar ({"token":...} / "x" / abc@def) masks only the header name and leaks the value
    for t in ['Cookie: {"token":"SEC1"} ERROR', 'Cookie: {"a": "SEC6"}', "Cookie: x@y SEC7"]:
        assert "SEC" not in AN.scrub(t), t
    # Red if: an unclosed quote is masked only to its first word / Authorization with scheme only and the credential folded onto
    # the next line together with diagnostic text
    out = AN.scrub('Cookie: foo="first SECA ERROR')
    assert "SECA" not in out
    out = AN.scrub("Authorization: Bearer\n  SECB 401\nFATAL x")
    assert "SECB" not in out and "FATAL x" in out
    # Red if: merged Set-Cookie (dates with spaces in attributes) / a trailing `, k=` chain on the same line leaks later cookies
    assert "SECM" not in AN.scrub("Set-Cookie: a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT, remember_me=SECM")
    assert "SECN" not in AN.scrub("Cookie: a=1 b c; tok=SECN")
    # Red if: a folded continuation with a spaced attribute date leaks the later `, remember_me=`
    out = AN.scrub("Set-Cookie: a=1\n  Expires=Wed, 21 Oct 2015 07:28:00 GMT, remember_me=SECRETM\nFATAL x")
    assert "SECRETM" not in out and "FATAL x" in out
    # Red if: trailing = is treated as unfinished -> Bearer base64 padding masks the next stack line entirely
    assert "at f (x.js:1)" in AN.scrub("Authorization: Bearer YWJjZA==\n    at f (x.js:1)")
    out = AN.scrub('Cookie: a=1\n  "QSECRET"; b=2 ERROR z\n    at f (x.js:1)')
    assert "QSECRET" not in out and "ERROR z" in out and "at f (x.js:1)" in out
    out = AN.scrub("[t] Cookie: theme=dark; sess=COOKIEVAL9; x=1 then ERROR z")
    assert "COOKIEVAL9" not in out and "then ERROR z" in out
    # Red if: shape regexes run on the whole text -> a trailing token swallows the next line's ERROR as its value
    f.write_text("got token\nERROR boom\n", encoding="utf-8")
    assert "ERROR boom" in "\n".join(AN._tail(f, 40))


def test_tail_keeps_single_overlong_last_line(tmp_path, monkeypatch):
    # Red if: a tail consisting of one huge line is dropped as a partial line -> empty evidence (the latest error is at its end)
    monkeypatch.setattr(AN, "TAIL_BYTES", 50)
    f = tmp_path / "x.log"
    f.write_text("old\n" + "Z" * 500 + " FATAL latest error\n", encoding="utf-8")
    out = AN._tail(f, 40)
    assert len(out) == 1 and out[0].endswith("FATAL latest error")


def test_non_owner_cannot_use_coord_capabilities(bl):
    # Red if _owner is removed: Sam could pause / drop backlog items via Elsa
    sam = SimpleNamespace(backlog=bl, actor="sam")
    for fn, p in ((K.queue_resume, {}), (K.backlog_drop, {"id": "bl-00000000", "text": "x"}), (K.backlog_list, {}), (K.dispatch_status, {})):
        with pytest.raises(BeforeEffectError, match="只有 Alex"):
            fn(p, sam)


def test_reopen_without_text_and_insert_after_itself(bl):
    it = mk(bl, "A")
    K.backlog_drop({"id": it.id, "text": "x"}, ctx(bl))
    assert K.backlog_reopen({"id": it.id}, ctx(bl))["status"] == "open"        # text is optional; omitting it must not KeyError
    with pytest.raises(ops.CoordError):
        ops.queue_add(bl, [it.id], after=it.id)
    assert not bl.get(it.id).auto                                              # rejection happens before any write


# ---------------- read-back trusts only the source of truth ----------------

class FakeDb:
    """In-memory fake backlog DB (same interface as backlogdb.Db: row / rows / apply / applied); down=True -> always
    Unreachable (like a real disconnect)."""

    def __init__(self):
        self.host, self.down, self.data, self.uids = "server", False, {}, set()

    def _chk(self):
        if self.down:
            from gideon.dev.backlogdb import Unreachable
            raise Unreachable("fake DB disconnected")

    def rows(self):
        self._chk()
        return [dict(r) for _, r in sorted(self.data.items())]

    def row(self, item_id):
        self._chk()
        r = self.data.get(item_id)
        return dict(r) if r else None

    def apply(self, uid, base_rev, row, verb):
        self._chk()
        if uid in self.uids:
            return "dup", None
        cur = self.data.get(row["id"])
        if (cur["rev"] if cur else 0) != base_rev:
            return "conflict", cur["rev"] if cur else None
        self.data[row["id"]] = {**row, "rev": base_rev + 1}
        self.uids.add(uid)
        return "applied", base_rev + 1

    def applied(self, uid):
        self._chk()
        return uid in self.uids


@pytest.fixture
def dbl(tmp_path):
    from gideon.dev.backlogdb import Outbox
    db = FakeDb()
    return B.Backlog(tmp_path / "repo", db=db, outbox=Outbox(tmp_path / "outbox")), db


def test_verify_add_offline_is_not_confirmed(dbl):
    # Red if: verify_add goes back to bl.get() (offline fallback to the optimistic "cache + outbox" view) -> an item only in the
    # outbox counts as read back
    bl, db = dbl
    db.down = True
    r = K.backlog_add({"title": "item created while disconnected"}, ctx(bl))
    assert "outbox" in bl.notice and bl.get(r["id"]).status == "open"     # visible in the (optimistic) view, but that is not a read-back
    with pytest.raises(Exception, match="disconnected"):                          # the executor records a verify exception as unknown
        K.verify_add({}, r, ctx(bl))
    db.down = False                                                        # DB back, outbox not flushed yet -> not in the DB
    with pytest.raises(ReadbackError, match="outbox"):                     # read-back error (the write graph re-reads with backoff), ⛔ not "no effect"
        K.verify_add({}, r, ctx(bl))
    bl.sync()
    assert K.verify_add({}, r, ctx(bl))[0] is True                         # counts only once it is really in the DB


def test_verify_transition_ignores_outbox_overlay(dbl):
    # Red if: verify_transition goes back to bl.get() (outbox overlaid on the view / cache when offline) -> an unlanded drop
    # reports as read back
    bl, db = dbl
    r = K.backlog_add({"title": "item created online"}, ctx(bl))
    assert K.verify_add({}, r, ctx(bl))[0] is True
    db.down = True
    res = K.backlog_drop({"id": r["id"], "text": "drop while disconnected"}, ctx(bl))
    assert res["status"] == "dropped"                                      # the handler returns an optimistic preview
    with pytest.raises(Exception, match="disconnected"):
        K.verify_transition({}, res, ctx(bl))
    db.down = False
    with pytest.raises(ReadbackError, match="outbox"):                     # still open in the DB; this drop did not land: still in the outbox
        K.verify_transition({}, res, ctx(bl))


def test_executor_receipt_unknown_when_db_offline(dbl, tmp_path, monkeypatch):
    # Red if: verify falls back to cache / outbox -> the real executor records an offline backlog.add as succeeded
    # (expected: receipt unknown)
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    bl, db = dbl
    db.down = True
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "_bl", lambda c: bl)
    ex = Executor(C.registry(), Store(tmp_path / "g.db"), lock_dir=tmp_path / "locks")
    out = ex.execute("backlog.add", {"title": "offline live-test item"}, principal_kind="cli", principal_id="alex",
                     request_id="bl-a6769cf1-t1")
    assert out.status == "unknown", out


def test_verify_note_not_fooled_by_older_note_in_store(dbl):
    # Red if: verify_transition reverts to "last log entry starts with note" / skips the uid check -> an older note in the DB
    # stands in for this note that only reached the outbox
    bl, db = dbl
    r = K.backlog_add({"title": "item with an old note"}, ctx(bl))
    old = K.backlog_note({"id": r["id"], "text": "old note"}, ctx(bl))
    assert K.verify_transition({}, old, ctx(bl))[0] is True
    db.down = True
    new = K.backlog_note({"id": r["id"], "text": "new note while disconnected"}, ctx(bl))
    assert new["uid"] and new["uid"] != old["uid"]
    db.down = False                                                        # DB back, outbox not flushed yet
    with pytest.raises(ReadbackError, match="outbox"):
        K.verify_transition({}, new, ctx(bl))
    bl.sync()
    assert K.verify_transition({}, new, ctx(bl))[0] is True


def test_coord_reopen_clears_dispatch_park(bl):
    # Red if: coordinator backlog.reopen changes status without clearing the park marker -> the queue (next_item) still skips it
    it = mk(bl, "A", auto=True)
    K.backlog_drop({"id": it.id, "text": "x"}, ctx(bl))
    D.park(D.Outcome(it.id, D.BLOCKED, "stuck"), seen=bl.get(it.id))   # dispatcher park carries the start snapshot (gen 0)
    assert it.id in D.parked_ids()
    assert K.backlog_reopen({"id": it.id}, ctx(bl))["status"] == "open"
    assert it.id not in D.parked_ids()
    d = D.Dispatcher(root=bl.root)
    assert d.next_item().id == it.id


# ---------------- bl-074d2d93: dispatch logs live on the dispatch host, non-dispatch hosts fetch them over ssh

def _dispatch_host(monkeypatch, reply):
    from gideon.dev import dispatchhost as DH
    sent = []

    def forward(argv, **kw):
        sent.append(argv)
        if isinstance(reply, Exception):
            raise reply
        return 0, reply, ""
    monkeypatch.setattr(DH, "forward_alias", lambda *a: "friday")
    monkeypatch.setattr(DH, "forward", forward)
    return sent


def test_field_evidence_comes_from_the_dispatch_host(bl, tmp_path, monkeypatch):
    # Red: a non-dispatch host still reads the local state dir (after the move, server holds old logs)
    old = tmp_path / "state"
    old.mkdir()
    (old / "dispatch.log").write_text("SERVER-OLD-LOG\n")
    monkeypatch.setattr(AN.D, "state_dir", lambda: old)
    sent = _dispatch_host(monkeypatch, json.dumps({"ok": True, "result": "【派活会话日志】FRIDAY-LOG"}))
    it = bl.add("some item", kind="bug", priority="P1", acceptance=["实测:x"])
    got = AN.field_evidence(f"为啥 {it.id} 卡住", "", bl)
    assert got == "【派活会话日志】FRIDAY-LOG"
    assert sent[0][:3] == ["dispatch", "coord", "field_evidence"] and json.loads(sent[0][4]) == {"ids": [it.id]}


@pytest.mark.parametrize("reply", ["forward failed", "", "not json", json.dumps({"ok": False, "error": "没有这个协调操作"})])
def test_field_evidence_says_unreadable_when_dispatch_host_is_out_of_reach(bl, tmp_path, monkeypatch, reply):
    # Red: local logs substituted when transport fails / unreadable, or the whole section silently disappears
    from gideon.dev import dispatchhost as DH
    old = tmp_path / "state"
    old.mkdir()
    (old / "dispatch.log").write_text("SERVER-OLD-LOG\n")
    monkeypatch.setattr(AN.D, "state_dir", lambda: old)
    _dispatch_host(monkeypatch, DH.ForwardError("ssh unreachable") if reply == "forward failed" else reply)
    it = bl.add("some item", kind="bug", priority="P1", acceptance=["实测:x"])
    got = AN.field_evidence(f"为啥 {it.id} 卡住", "", bl)
    assert "SERVER-OLD-LOG" not in got and got.count("读不到:派活机连不上") == 4 and it.id in got


def test_dispatch_host_collects_its_own_masked_evidence(bl, tmp_path, monkeypatch):
    # Red: the dispatch host lacks the op / evidence not masked before return / a malformed item id is read anyway
    sd = tmp_path / "friday-state"
    sd.mkdir()
    (sd / "dispatch.log").write_text("FRIDAY-LOG token=SECRETVALUE123456\n")
    monkeypatch.setattr(AN.D, "state_dir", lambda: sd)
    monkeypatch.setattr(ops.D, "state_in_db", lambda: True)
    monkeypatch.setattr(ops.D, "server_gate", lambda: "")
    monkeypatch.setattr(ops.B, "Backlog", lambda: bl)
    out = ops.run_local("field_evidence", {"ids": ["../../etc/passwd"]})
    assert out["ok"] and "FRIDAY-LOG" in out["result"] and "SECRETVALUE123456" not in out["result"]
    assert "passwd" not in out["result"]
