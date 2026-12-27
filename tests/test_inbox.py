# -*- coding: utf-8 -*-
"""Unified message table: config validation / plugin catalogue check / redaction / idempotent dedupe and read-back / watermark advances only after a successful write / archive / push entry.
DB = a throwaway pgdb PG; plugins are all fed fakes."""
from __future__ import annotations

import json
import sys
import tomllib
import types
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon.dev import backlogdb as BD
from gideon.inbox import core as C
from gideon.inbox import scrub as S
from gideon.inbox import sync as Y
from gideon.inbox.store import MsgStore, UnknownWrite

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def reg():
    return CFG.registry()


def src(**kw) -> C.Source:
    base = dict(id="hotmail-alt", plugin="hotmail", title="", fetch="poll", access="read", reply_via="",
                account_kind="email", account="alex.alt@example.com", scrub=("secrets", "cards"), runs_on="server",
                retain_days=400, enabled=True, opts={})
    base.update(kw)
    return C.Source(**base)


# ---------------------------------------------------------------- config / plugin catalogue

def test_real_config_validates_and_every_source_has_plugin_doc():
    # Red if: the real config fails validation; or a new source has no plugin md / INDEX does not list it (acceptance: plugin INDEX.md + one md per plugin)
    srcs, _ = C.load()
    assert {s.plugin for s in srcs} >= {"gmail", "hotmail", "lark_chat", "klasso"}
    index = (ROOT / "docs/design/inbox-sources/INDEX.md").read_text(encoding="utf-8")
    for s in srcs:
        assert (ROOT / f"docs/design/inbox-sources/{s.plugin}.md").is_file(), s.plugin
        assert f"`{s.id}`" in index and f"{s.plugin}.md" in index, s.id
    for p in (ROOT / "src/gideon/inbox/sources").glob("[a-z]*.py"):
        assert (ROOT / f"docs/design/inbox-sources/{p.stem}.md").is_file(), f"plugin {p.stem} has no md doc"


def test_validate_rejects_bad_declarations():
    # Red if: any check is removed — a read-only plugin marked replyable, read-only with a reply channel, reply channel not allowed by the plugin, no secrets, machine / account not registered,
    # fetch not in plugin MODES, plugin missing, unknown rule, retention too short, duplicate id
    r = reg()
    cases = {
        "cannot reply": src(id="hm", plugin="hotmail", account="alex.alt@example.com", access="reply",
                      reply_via="gmail.send_reply"),
        "read-only source cannot set reply_via": src(id="a1", reply_via="gmail.send_reply"),
        "not among what plugin gmail allows": src(id="a2", plugin="gmail", account="alex@example.com", access="reply",
                               reply_via="school.klasso_reply"),
        "must include": src(id="a3", scrub=("cards",)),
        "not a registered machine": src(id="a4", runs_on="nowhere"),
        "no owner registered": src(id="a5", account="stranger@example.com"),
        "supports": src(id="a6", fetch="push"),
        "no plugin": src(id="a7", plugin="nosuch"),
        "unknown redaction rule": src(id="a8", scrub=("secrets", "rot13")),
        "retain_days": src(id="a9", retain_days=3),
    }
    for want, s in cases.items():
        errs = C.validate([s], r)
        assert any(want in e for e in errs), (want, errs)
    assert any("duplicate" in e for e in C.validate([src(id="dup"), src(id="dup")], r))
    assert C.validate([src()], r) == []


def test_load_raises_on_invalid_file(tmp_path):
    # Red if: sources are returned although validation failed (cron runs a bad config) / a missing field blows up as KeyError instead of saying so
    p = tmp_path / "inbox.toml"
    p.write_text('[[source]]\nid = "x1"\nplugin = "hotmail"\nfetch = "poll"\naccess = "reply"\nreply_via = "gmail.send_reply"\n'
                 'account_kind = "email"\naccount = "alex.alt@example.com"\nscrub = ["secrets"]\nruns_on = "server"\n', encoding="utf-8")
    with pytest.raises(C.InboxError, match="cannot reply"):
        C.load(p)
    p.write_text('[[source]]\nid = "x1"\n', encoding="utf-8")
    with pytest.raises(C.InboxError, match="wrong shape"):
        C.load(p)


# ---------------------------------------------------------------- redaction / table rows

def test_scrub_keeps_order_numbers_masks_codes_and_cards():
    # Red if: redaction also masks order / tracking numbers / amounts (Elsa cannot follow up); or misses codes / card numbers
    t = ("Order 1039250 via Purolator 335990752784, $25 credit. Your verification code is 48213377. "
         "验证码:91827364\ncard 4111 1111 1111 1111 on file")       # card number on its own line: ⛔ otherwise the previous line's code label masks the whole line and cards goes untested
    out = S.apply(("secrets", "cards"), t)
    for keep in ("1039250", "335990752784", "$25 credit"):
        assert keep in out
    for gone in ("48213377", "91827364", "4111 1111 1111 1111"):
        assert gone not in out
    assert "on file" in out and "〔卡号〕" in out
    assert S.cards("4111111111111112") == "4111111111111112"          # failing Luhn is left alone
    # a card number right next to other digits (the whole run fails Luhn) is found too; dates / phones are left alone (dev-review round 1)
    assert S.cards("4111 1111 1111 1111 2026") == "〔卡号〕 2026"
    assert S.cards("exp 12 4111-1111-1111-1111 cvv") == "exp 12 〔卡号〕 cvv"
    assert S.cards("2026-12-12 call 604 555 1234") == "2026-12-12 call 604 555 1234"
    assert S.cards(" ".join(["7"] * 5000)).count("7") == 5000


def test_row_direction_from_account_owner_not_display_name():
    # Red if: direction judged by display name (Alex's own mail signed Sam Lee taken as someone else's) / participants not deduped / over-long not cut
    s = src()
    mine = C.Msg(ext_id="<a@x>", sent_at=NOW, sender="Sam Lee <alex.alt@example.com>", sender_actor="alex",
                 participants=("A@x.com", "a@x.com", ""), body="x" * 50)
    r = C.row(s, "alex", mine, max_body=10, fetched=NOW)
    assert r["direction"] == "out" and r["owner_actor"] == "alex" and r["participants"] == ["A@x.com"]
    assert r["body"].startswith("x" * 10) and "truncated" in r["body"]
    theirs = replace(mine, sender_actor=None, sender="Alex <spoof@example.com>")
    assert C.row(s, "alex", theirs)["direction"] == "in"
    with pytest.raises(C.InboxError):
        C.row(s, "alex", replace(mine, ext_id="  "))


def test_row_scrubs_thread_and_attachment_names():
    # Red if: subject-derived thread / attachment filenames skip redaction, codes / card numbers enter the table as is (dev-review round 2)
    m = C.Msg(ext_id="x", sent_at=NOW, thread=C.subject_thread("Your verification code is 482133"),
              attachments=[{"name": "card 4111 1111 1111 1111.pdf", "type": "application/pdf", "size": 1}])
    r = C.row(src(), "alex", m)
    assert "482133" not in r["thread"] and "4111" not in r["attachments"][0]["name"] and r["ext_id"] == "x"


def test_threads_and_times():
    # Red if: Re: / Chinese reply prefixes not stripped (one thread split in two) / References root unused / zoneless time taken as local / unparsable drops the whole item / long key just cut
    assert C.subject_thread("Re: RE: RPP Select Accounts Order 1039250") == C.subject_thread("RPP Select  Accounts Order 1039250")
    assert C.subject_thread("回复：报名") == "subj:报名"
    assert C.header_thread("<c>", "<b>", "<a> <b>") == "<a>" and C.header_thread("<a>") == "<a>"
    assert C.parse_time("2026-09-03T20:00:16.741000", NOW).tzinfo is not None
    assert C.parse_time("2026-09-03T20:00:16", NOW).hour == 20
    assert C.parse_time("Thu, 10 Dec 2026 18:27:45 +0000", NOW) == datetime(2026, 12, 10, 18, 27, 45, tzinfo=timezone.utc)
    assert C.parse_time("bogus", NOW) == NOW and C.parse_time(1797089831.5, NOW).year == 2026
    assert len(C.ext_key("x" * 400)) == C.EXT_MAX and C.ext_key("a" * 400) != C.ext_key("a" * 399 + "b")


# ---------------------------------------------------------------- the table (throwaway PG)

@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return MsgStore(c.pg("gideon_rw", name))


def mkrow(ext, *, source="hotmail-alt", body="hi", sent=NOW, **kw):
    m = C.Msg(ext_id=ext, sent_at=sent, body=body, sender="x@y.com", participants=("x@y.com",), ref={"id": ext},
              attachments=[{"name": "a.pdf", "type": "application/pdf", "size": 3, "data": b"zz"}], **kw)
    return C.row(src(id=source), "alex", m, fetched=NOW)


def test_store_put_is_idempotent_and_reads_back(store):
    # Red if: replay writes duplicate rows / the original that arrived first is overwritten / attachment data enters the table / NUL, U+2028 make the whole batch fail
    rows = [mkrow("<1@x>", body="first\x00  line"), mkrow("<2@x>")]
    assert store.put(rows) == (2, 0)
    assert store.put([mkrow("<1@x>", body="CHANGED"), mkrow("<3@x>")]) == (1, 1)
    got = {r["ext_id"]: r for r in store.recent(source="hotmail-alt")}
    assert set(got) == {"<1@x>", "<2@x>", "<3@x>"}
    assert got["<1@x>"]["body"] == "first  line"
    assert got["<1@x>"]["attachments"] == [{"name": "a.pdf", "size": 3, "type": "application/pdf"}]
    assert store.counts()["hotmail-alt"]["n"] == 3
    assert store.recent(grep="CHANGED") == []


def test_store_archive_hides_old_rows_without_deleting(store):
    # Red if: archiving deletes rows / default queries still include them / a second archive counts again
    store.put([mkrow("<old>", sent=NOW - timedelta(days=500)), mkrow("<new>")])
    assert store.archive("hotmail-alt", NOW - timedelta(days=400)) == 1
    assert store.archive("hotmail-alt", NOW - timedelta(days=400)) == 0
    assert [r["ext_id"] for r in store.recent()] == ["<new>"]
    assert {r["ext_id"] for r in store.recent(archived=True)} == {"<old>", "<new>"}


def test_store_rw_role_cannot_delete(store):
    # Red if: a migration grants gideon_rw DELETE (retention = archiving, ⛔ no row deletes)
    store.put([mkrow("<1>")])
    with pytest.raises(BD.SqlError):
        store.pg.run("DELETE FROM gideon.inbox_msg;")


class LostPg:
    """Written, but on read-back the DB does not answer (lost) / returns fewer (empty)."""
    def __init__(self, inner, mode):
        self.inner, self.mode = inner, mode

    def run(self, sql):
        if sql.startswith("SELECT coalesce(jsonb_object_agg(ext_id"):
            if self.mode == "lost":
                raise BD.UnknownOutcome("timeout")
            if self.mode == "stale":                    # the row is there but the body is not this write's (update did not take)
                return json.dumps({k: "0" * 32 for k in json.loads(self.inner.run(sql))})
            return "{}"
        return self.inner.run(sql)


def test_store_readback_mismatch_is_unknown(store):
    # Red if: a failed / empty read-back still counts as success (caller advances the watermark, messages lost); an updatable source whose body was not updated counts as success
    for mode in ("lost", "empty"):
        with pytest.raises(UnknownWrite):
            MsgStore(LostPg(store.pg, mode)).put([mkrow(f"<{mode}>")])
    stale = MsgStore(LostPg(store.pg, "stale"))
    assert stale.put([mkrow("<s>")]) == (1, 0)                      # non-updatable source: being there is enough (the first original is kept)
    with pytest.raises(UnknownWrite):
        stale.put([mkrow("<s>", body="newer")], mutable=True)


# ---------------------------------------------------------------- sync: the watermark advances only after a successful write

def fake_plugin(monkeypatch, msgs, state, boom=None):
    mod = types.ModuleType("gideon.inbox.sources.fakesrc")
    mod.MODES, mod.CAN_REPLY, mod.REPLY_VIA = ("poll", "push"), False, ()
    calls = []

    def poll(s, st, ctx):
        calls.append(dict(st))
        if boom:
            raise boom
        return C.Batch(list(msgs), dict(state))
    mod.poll = poll
    monkeypatch.setitem(sys.modules, "gideon.inbox.sources.fakesrc", mod)
    return calls


def ctx(tmp_path, **deps):
    return C.Ctx(reg=reg(), now=NOW, state_dir=tmp_path, deps=deps)


def test_sync_advances_watermark_only_after_write(store, tmp_path, monkeypatch):
    # Red if: new watermark saved although the write is unknown / failed (those messages lost forever); dry run saves it; success does not save it (re-read every round); duplicates within a batch collide
    s = src(id="fake", plugin="fakesrc")
    msgs = [C.Msg(ext_id="<1>", sent_at=NOW, body="a"), C.Msg(ext_id="<1>", sent_at=NOW, body="dup in batch")]
    fake_plugin(monkeypatch, msgs, {"last": 9})
    rep = Y.sync_one(s, store=store, ctx=ctx(tmp_path), real=False)
    assert rep.status == "dry" and Y.load_state(tmp_path, "fake") == {}
    rep = Y.sync_one(s, store=MsgStore(LostPg(store.pg, "lost")), ctx=ctx(tmp_path), real=True)
    assert rep.status == "unknown" and Y.load_state(tmp_path, "fake") == {}
    # that write had actually landed (only the read-back got no reply): rerun is idempotent — no extra rows, the watermark is saved once read-back succeeds
    rep = Y.sync_one(s, store=store, ctx=ctx(tmp_path), real=True)
    assert (rep.status, rep.new, rep.dup, rep.read) == ("ok", 0, 1, 1) and Y.load_state(tmp_path, "fake") == {"last": 9}
    assert store.counts()["fake"]["n"] == 1
    fake_plugin(monkeypatch, [C.Msg(ext_id="<2>", sent_at=NOW, body="b")], {"last": 10})
    rep = Y.sync_one(s, store=store, ctx=ctx(tmp_path), real=True)
    assert (rep.new, rep.dup) == (1, 0) and Y.load_state(tmp_path, "fake") == {"last": 10}
    assert rep.sample == []                     # a real run ⛔ must not print message content into the cron log (logship uploads it; dev-review round 1)


def test_watermark_save_failure_does_not_stop_other_sources(store, tmp_path, monkeypatch):
    # Red if: one source failing to save its watermark throws through the whole round and later sources do not run (dev-review round 1)
    fake_plugin(monkeypatch, [C.Msg(ext_id="<1>", sent_at=NOW)], {"last": 1})
    real_save = Y.save_state

    def flaky(root, sid, state):
        if sid == "first":
            raise OSError("disk full")
        real_save(root, sid, state)
    monkeypatch.setattr(Y, "save_state", flaky)
    reps = Y.sync([src(id="first", plugin="fakesrc"), src(id="second", plugin="fakesrc")], store=store, ctx=ctx(tmp_path),
                  host="server", real=True)
    assert [r.status for r in reps] == ["error", "ok"] and "saving watermark failed" in reps[0].note


def test_sync_one_source_failing_does_not_stop_others(store, tmp_path, monkeypatch):
    # Red if: one source raising stops the round; runs_on elsewhere / disabled / push sources are fetched anyway
    fake_plugin(monkeypatch, [], {}, boom=C.SourceError("stored mail file is not at"))
    srcs = [src(id="bad", plugin="fakesrc"), src(id="other", plugin="fakesrc", runs_on="mac"),
            src(id="off", plugin="fakesrc", enabled=False), src(id="pushy", plugin="fakesrc", fetch="push")]
    reps = Y.sync(srcs, store=store, ctx=ctx(tmp_path), host="server", real=True)
    assert [r.status for r in reps] == ["error", "skip", "skip", "skip"]
    assert "stored mail file is not at" in reps[0].note


def test_error_notes_never_carry_raw_exception_text(store, tmp_path, monkeypatch):
    # Red if: raw DB / parse exception text (may carry psql stdout = unredacted messages) enters the cron log; our own notes get swallowed (dev-review round 2)
    fake_plugin(monkeypatch, [], {}, boom=BD.SqlError("ERROR: ... 王小明 的验证码 123456"))
    rep = Y.sync_one(src(id="fake", plugin="fakesrc"), store=store, ctx=ctx(tmp_path), real=True)
    assert rep.status == "error" and rep.note == "SqlError"
    fake_plugin(monkeypatch, [], {}, boom=C.SourceError("stored mail file is not at /x"))
    assert "stored mail file is not at" in Y.sync_one(src(id="fake", plugin="fakesrc"), store=store, ctx=ctx(tmp_path), real=True).note


def test_push_sources_still_archived(store, tmp_path, monkeypatch):
    # Red if: push sources are not fetched and so never archived, pushed messages stay in default queries forever (dev-review round 2)
    fake_plugin(monkeypatch, [], {})
    store.put([mkrow("<old>", source="pushy", sent=NOW - timedelta(days=500))])
    reps = Y.sync([src(id="pushy", plugin="fakesrc", fetch="push")], store=store, ctx=ctx(tmp_path), host="server", real=True)
    assert reps[0].archived == 1 and store.recent(source="pushy") == []


def test_corrupt_watermark_is_error_not_reset(tmp_path, monkeypatch):
    # Red if: a corrupt watermark file is taken as empty (Gmail backfills the whole range, silently starting over)
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "fake.json").write_text("{bad", encoding="utf-8")
    calls = fake_plugin(monkeypatch, [], {})
    rep = Y.sync_one(src(id="fake", plugin="fakesrc"), store=None, ctx=ctx(tmp_path), real=True)
    assert rep.status == "error" and "watermark" in rep.note and calls == []


def test_feed_push_source(store, tmp_path, monkeypatch):
    # Red if: the push entry does not redact / does not judge direction / lets a poll source be pushed / can be pushed outside runs_on
    fake_plugin(monkeypatch, [], {})
    p = tmp_path / "inbox.toml"
    p.write_text('[[source]]\nid = "pushy"\nplugin = "fakesrc"\nfetch = "push"\naccess = "read"\naccount_kind = "email"\n'
                 'account = "alex@example.com"\nscrub = ["secrets"]\nruns_on = "server"\n'
                 '[[source]]\nid = "polly"\nplugin = "fakesrc"\nfetch = "poll"\naccess = "read"\naccount_kind = "email"\n'
                 'account = "alex@example.com"\nscrub = ["secrets"]\nruns_on = "server"\n', encoding="utf-8")
    m = C.Msg(ext_id="t1", sent_at=NOW, body="password: hunter2", sender_actor="alex")
    with pytest.raises(C.InboxError, match="only received on server"):
        Y.feed("pushy", [m], store=store, reg=reg(), path=p, now=NOW, host="mac")      # another machine posing as this source
    assert Y.feed("pushy", [m], store=store, reg=reg(), path=p, now=NOW, host="server") == (1, 0)
    got = store.recent(source="pushy")[0]
    assert "hunter2" not in got["body"] and got["direction"] == "out"
    with pytest.raises(C.InboxError, match="push"):
        Y.feed("polly", [m], store=store, reg=reg(), path=p, host="server")


def test_cli_check_real_config(capsys):
    # Red if: CLI check errors on the real config / exit code is not 0
    assert Y.main(["check"]) == 0
    assert "sources validated" in capsys.readouterr().out


def test_service_registered_on_server():
    # Red if: cron not registered / missing --real / on the wrong machine
    svc = next(s for s in tomllib.loads((ROOT / "config/services.toml").read_text(encoding="utf-8"))["service"]
               if s["id"] == "inbox-sync")
    assert svc["host"] == "server" and "services/inbox_sync/sync.py sync --real" in svc["command"]
