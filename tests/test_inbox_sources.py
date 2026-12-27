# -*- coding: utf-8 -*-
"""Secretary source plugins: Gmail (fake IMAP) / stored Hotmail mail (carrier case: signed Sam Lee but still Alex) / WeChat iPad (pseudonyms only,
never real names) / Elsa and system bot chats / Klasso conversation spool; each checks watermark, identity, original-text reference, and does one table write.

Chinese by design: chat samples, bot replies and stored labels."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from gideon import config as CFG
from gideon.dev import backlogdb as BD
from gideon.inbox import core as C
from gideon.inbox import sync as Y
from gideon.inbox.sources import gmail as G
from gideon.inbox.sources import hotmail as H
from gideon.inbox.sources import lark_chat as L
from gideon.inbox.sources import klasso as SS
from gideon.inbox.store import MsgStore

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def conf_src(sid):
    srcs, _ = C.load()
    return next(s for s in srcs if s.id == sid)


def ctx(tmp_path, reg=None, **deps):
    return C.Ctx(reg=reg or CFG.registry(), now=NOW, state_dir=tmp_path, deps=deps)


@pytest.fixture
def db(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return c.pg("gideon_rw", name)


# ---------------------------------------------------------------- Hotmail (carrier mail case)

FV = [("orderupdates@examplewireless.example", "Re: VIP Select Accounts Order 1000001",
       "Hello Sam Lee, your order 1000001 shipped via Courier 100020003000."),
      ("preferred@examplewireless.example", "VIP Courtesy Updates for Jordan",
       "Hello Sam Lee, a $25 credit will be applied. Your verification code is 12345678.")]


def hotmail_store(tmp_path, n_fv=11, extra=()):
    mails = []
    for i in range(n_fv):
        frm, title, text = FV[i % 2]
        mails.append({"id": f"<fv{i}@mx.example>", "title": title, "from": "FV Wireless", "from_addr": frm,
                      "published": f"Wed, {2 + i % 5:02d} Dec 2026 17:54:42 +0000", "sent_at": 1796000000 + i * 3600,
                      "text": text, "excerpt": text[:20], "stored_at": 1797000000.0 + i, "has_body": True, "link": "https://x"})
    mails.extend(extra)
    p = tmp_path / "deals" / "hotmail-alt.mails.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"user": "alex.alt@example.com", "updated": 1, "mails": mails[::-1]}), encoding="utf-8")
    return p


def test_hotmail_carrier_owner_is_alex_and_all_eleven_land(tmp_path, db):
    # Red if: identified by the Sam Lee signature (owner / sender taken as Sam) / not all 11 in the table / one Re: thread split / verification code stored /
    # mail Alex sent from their own address (display name Sam Lee) not counted as out (acceptance: the account owner = the person; this test locks the case)
    own = {"id": "<self@hm>", "title": "Re: VIP Select Accounts Order 1000001", "from": "Sam Lee", "from_addr": "ALEX.ALT@example.com",
           "sent_at": 1796100000, "text": "Thanks, Sam Lee", "stored_at": 1797000100.0}
    hotmail_store(tmp_path, extra=[own])
    s = conf_src("hotmail-alt")
    store = MsgStore(db)
    rep = Y.sync_one(s, store=store, ctx=ctx(tmp_path), real=True)
    assert (rep.status, rep.new) == ("ok", 12), rep
    rows = store.recent(source="hotmail-alt", limit=100)
    fv = [r for r in rows if "examplewireless" in r["sender"]]
    assert len(fv) == 11
    assert all(r["owner_actor"] == "alex" and r["sender_actor"] is None and r["direction"] == "in" for r in fv)
    assert all("alex.alt@example.com" in r["participants"] for r in fv)
    assert len({r["thread"] for r in fv if "1000001" in r["subject"]}) == 1
    assert not any("12345678" in r["body"] for r in rows) and any("100020003000" in r["body"] for r in rows)
    me = next(r for r in rows if r["ext_id"] == "<self@hm>")
    assert (me["sender_actor"], me["direction"], me["owner_actor"]) == ("alex", "out", "alex")
    assert "sam" not in {r["sender_actor"] for r in rows} | {r["owner_actor"] for r in rows}
    assert me["ref"] == {"id": "<self@hm>", "store": "deals/hotmail-alt.mails.json"}
    assert not any("link" in r["ref"] for r in rows)        # web-view links may carry signatures / tokens, never into ref
    # watermark: another round re-reads nothing; only new mail is read
    assert Y.sync_one(s, store=store, ctx=ctx(tmp_path), real=True).read == 0


def test_hotmail_reads_new_ids_even_if_clock_went_back(tmp_path):
    # Red if: stored_at wall clock used as watermark, so mail stored after a clock step back is skipped forever
    s = conf_src("hotmail-alt")
    hotmail_store(tmp_path, 2)
    b = H.poll(s, {}, ctx(tmp_path))
    late = {"id": "<late@x>", "title": "x", "from_addr": "a@b.com", "stored_at": 1.0, "text": "t"}
    hotmail_store(tmp_path, 2, extra=[late])
    assert [m.ext_id for m in H.poll(s, b.state, ctx(tmp_path)).msgs] == ["<late@x>"]


def test_hotmail_store_problems_are_source_errors(tmp_path):
    # Red if: stored file gone / belongs to another account / path escapes the state dir is silently treated as no new mail
    s = conf_src("hotmail-alt")
    with pytest.raises(C.SourceError, match="is not at"):
        H.poll(s, {}, ctx(tmp_path))
    p = hotmail_store(tmp_path, 1)
    p.write_text(json.dumps({"user": "other@hotmail.com", "mails": []}), encoding="utf-8")
    with pytest.raises(C.SourceError, match="not the source account"):
        H.poll(s, {}, ctx(tmp_path))
    bad = C.Source(**{**s.__dict__, "opts": {"store": "../etc/passwd"}})
    with pytest.raises(C.SourceError, match="relative path"):
        H.poll(bad, {}, ctx(tmp_path))


# ---------------------------------------------------------------- Gmail (fake IMAP)

class FakeIM:
    ALL_MAIL = "[Gmail]/All Mail"
    USER = "alex@example.com"

    class MailError(RuntimeError):
        pass

    def __init__(self, uids, uv=7, fail=None, sent=None, since=None):
        self.uids, self.uv, self.fail, self.calls, self.closed = uids, uv, fail, [], 0
        self.sent = {u for u in uids if u % 2 == 0} if sent is None else set(sent)
        self.since = list(uids) if since is None else since

    def connect(self):
        if self.fail == "login":
            raise self.MailError("Gmail IMAP login rejected")
        im = self

        class Conn:
            def logout(self):
                im.closed += 1

            def uid(self, cmd, uid, what):
                assert cmd == "FETCH" and what == "(X-GM-LABELS)"
                lab = b'"\\\\Sent"' if int(uid) in im.sent else b'"\\\\Inbox"'
                return "OK", [b"1 (X-GM-LABELS (" + lab + b") UID " + str(uid).encode() + b")"]
        return Conn()

    def select_inbox(self, c, box):
        self.calls.append(("select", box))
        return self.uv, max(self.uids, default=0) + 1

    def uids_since(self, c, since):
        self.calls.append(("since", since))
        return list(self.since)

    def uids_after(self, c, last):
        self.calls.append(("after", last))
        return [u for u in self.uids if u > last]

    def fetch_headers(self, c, uid):
        if self.fail == "fetch":
            raise self.MailError("UID FETCH failed")
        if self.fail == f"parse:{uid}":
            raise AttributeError("'Header' object has no attribute 'strip'")
        mine = uid % 2 == 0
        return {"uid": uid, "gone": False, "from_name": "Sam Lee" if mine else "Acme",
                "from_addr": "alex@example.com" if mine else "billing@acme.example", "to": ["x@y.com"], "cc": [],
                "subject": f"Re: bill {uid}", "date": "Thu, 10 Dec 2026 18:27:45 +0000", "message_id": f"<m{uid}@g>",
                "in_reply_to": "", "references": "<root@g> <m1@g>", "gm_msgid": f"17{uid}"}

    def fetch_body(self, c, uid):
        if self.fail == f"gone:{uid}":
            return {"text": "", "attachments": [], "gone": True}
        return {"text": "card 4111 1111 1111 1111 total $80", "attachments": [{"name": "bill.pdf", "type": "application/pdf",
                                                                                "size": 9, "data": b"%PDF"}]}


def test_gmail_backfill_then_incremental_and_identity(tmp_path):
    # Red if: no backfill on first round / no batching past the per-round cap / watermark stuck or skipping unread ones / own mail (display name Sam Lee) not Alex /
    # attachment content stored / card number stored / connection not closed
    s = conf_src("gmail-alex")
    s = C.Source(**{**s.__dict__, "opts": {**s.opts, "max_per_run": 3}})
    im = FakeIM([1, 2, 3, 4, 5])
    b = G.poll(s, {}, ctx(tmp_path, imap=im))
    assert ("since", "12-Nov-2026") in im.calls and [m.ref["uid"] for m in b.msgs] == [1, 2, 3]
    assert b.state == {"uidvalidity": 7, "last_uid": 3, "box": "[Gmail]/All Mail", "since": "12-Nov-2026"} and "2 more to read next round" in b.note
    mine = next(m for m in b.msgs if m.ref["uid"] == 2)
    assert mine.sender_actor == "alex" and mine.thread == "<root@g>"
    rows = [C.row(s, "alex", m) for m in b.msgs]
    assert rows[1]["direction"] == "out" and rows[0]["direction"] == "in"
    assert rows[0]["attachments"] == [{"name": "bill.pdf", "type": "application/pdf", "size": 9}]
    assert "4111" not in rows[0]["body"] and "$80" in rows[0]["body"]
    # backfill unfinished: next round searches the same SINCE (never switch to UID 3+1:*, which would also pull mail outside SINCE)
    im.since = [1, 2, 3, 5]                                  # 4 has an older date and was moved into All Mail later
    b2 = G.poll(s, b.state, ctx(tmp_path, imap=im))
    assert im.calls.count(("since", "12-Nov-2026")) == 2 and [m.ref["uid"] for m in b2.msgs] == [5]
    assert b2.state == {"uidvalidity": 7, "last_uid": 5, "box": "[Gmail]/All Mail"}
    b3 = G.poll(s, b2.state, ctx(tmp_path, imap=im))
    assert ("after", 5) in im.calls and b3.msgs == []
    b4 = G.poll(s, {**b2.state, "uidvalidity": 6}, ctx(tmp_path, imap=im))     # UIDVALIDITY changed → backfill
    assert "UIDVALIDITY / mailbox changed" in b4.note and im.closed == 4


def test_gmail_empty_backfill_starts_at_mailbox_end_and_spoofed_from(tmp_path):
    # Red if: an empty backfill window records last_uid = 0 (next round reads the whole mailbox history) / a mail gone after its header was read is stored with empty body /
    # From says this mailbox but lacks the \\Sent label (forged incoming mail) is counted as sent by the owner
    s = conf_src("gmail-alex")
    b = G.poll(s, {}, ctx(tmp_path, imap=FakeIM([7, 8, 9], since=[])))
    assert b.msgs == [] and b.state["last_uid"] == 9 and "since" not in b.state
    b = G.poll(s, {}, ctx(tmp_path, imap=FakeIM([2, 4, 5], fail="gone:5", sent=[4])))
    by = {m.ref["uid"]: m for m in b.msgs}
    assert set(by) == {2, 4} and b.state["last_uid"] == 5
    assert by[4].sender_actor == "alex" and by[2].sender_actor is None       # 2: From alex but not in Sent


def test_gmail_dedupes_by_gmail_id_and_survives_bad_message(tmp_path):
    # Red if: deduped by the sender's Message-ID (two colliding mails merged) / one unparsable mail stalls the round (same one retried forever) /
    # old last_uid reused after the mail folder changed (UIDVALIDITY happens to match) / another account configured but the hard-coded mailbox logged in
    s = conf_src("gmail-alex")
    im = FakeIM([1, 2, 3], fail="parse:2")
    b = G.poll(s, {}, ctx(tmp_path, imap=im))
    assert [m.ext_id for m in b.msgs] == ["gm:171", "uid:7:2", "gm:173"] and b.state["last_uid"] == 3
    assert "1 mails failed to parse" in b.note and b.msgs[1].ref["uid"] == 2
    b2 = G.poll(C.Source(**{**s.__dict__, "opts": {**s.opts, "box": "INBOX"}}), b.state, ctx(tmp_path, imap=FakeIM([1, 2, 3])))
    assert "mailbox changed" in b2.note and len(b2.msgs) == 3
    with pytest.raises(C.SourceError, match="can only read"):
        G.poll(C.Source(**{**s.__dict__, "account": "other@gmail.com"}), {}, ctx(tmp_path, imap=FakeIM([1])))


def test_gmail_errors_are_source_errors(tmp_path):
    # Red if: rejected login / failed fetch is swallowed (watermark still advances) or blows up the whole round
    s = conf_src("gmail-alex")
    for fail in ("login", "fetch"):
        with pytest.raises(C.SourceError):
            G.poll(s, {}, ctx(tmp_path, imap=FakeIM([1], fail=fail)))


# ---------------------------------------------------------------- Elsa / system bot chats

def test_lark_chat_by_bot_with_principal_named_speakers(tmp_path, db):
    # Red if: what Sam said counted as Alex (or out) / other bots (elsa-replay, system) mixed into elsa-chat / watermark stuck /
    # history backfilled when a topic first enters the DB (speaker filled with whoever asked later) treated as verified identity / U+2028 / U+0085 in body breaks the batch read /
    # a message just stored, bot not yet replied, marked "unverified" for good as soon as read
    rows = [("elsa", "t1", "m1", "user", "Alex", "明天几点接 Mia"), ("elsa", "t1", "m1:reply", "bot", "Gideon", "15:00"),
            ("elsa", "t2", "m0", "user", "Alex", "群里别人早先说的\u2028第二\x85行"),     # backfilled on the topic's first entry: speaker is whoever asked later
            ("elsa", "t2", "m2", "user", "Sam", "钢琴课取消了吗"), ("elsa", "t2", "m2:reply", "bot", "Gideon", "取消了"),
            ("elsa-replay", "t9", "m9", "user", "Alex", "replay"),
            ("system", "t3", "m3", "user", "Alex", "看排期"), ("system", "t3", "m3:reply", "bot", "Gideon", "3 条")]
    def put(bot, th, mid, role, sp, body, at):
        db.run(f"INSERT INTO gideon.convo_turn (bot, thread_key, message_id, role, speaker, body, created) VALUES "
               f"({BD.lit(bot)}, {BD.lit(th)}, {BD.lit(mid)}, {BD.lit(role)}, {BD.lit(sp)}, {BD.lit(body)}, "
               f"{BD.lit(at.isoformat())}::timestamptz);")
    for r in rows:
        put(*r, NOW - timedelta(hours=1))
    put("elsa", "t5", "m5", "user", "Alex", "刚问的", NOW - timedelta(minutes=1))       # bot still replying
    put("elsa", "t6", "m6:reply", "bot", "Gideon", "别的话题后来的回复", NOW)               # rows after the pending one must wait too (watermark never passes it)
    store = MsgStore(db)
    c = ctx(tmp_path, pg=db, schema="gideon")
    for sid in ("elsa-chat", "system-chat"):
        assert Y.sync_one(conf_src(sid), store=store, ctx=c, real=True).status == "ok"
    elsa = {r["body"]: r for r in store.recent(source="elsa-chat")}
    assert set(elsa) == {"明天几点接 Mia", "15:00", "钢琴课取消了吗", "取消了", "群里别人早先说的 第二 行"}
    back = elsa["群里别人早先说的 第二 行"]
    assert back["sender_actor"] is None and back["direction"] == "in" and "未核" in back["sender"]
    assert (elsa["明天几点接 Mia"]["sender_actor"], elsa["明天几点接 Mia"]["direction"]) == ("alex", "out")
    assert (elsa["钢琴课取消了吗"]["sender_actor"], elsa["钢琴课取消了吗"]["direction"]) == ("sam", "in")
    assert elsa["15:00"]["sender_actor"] is None and elsa["15:00"]["sender"] == "Gideon"
    assert sorted(r["body"] for r in store.recent(source="system-chat")) == ["3 条", "看排期"]
    assert Y.sync_one(conf_src("elsa-chat"), store=store, ctx=c, real=True).read == 0   # "刚问的" still held back
    put("elsa", "t5", "m5:reply", "bot", "Gideon", "答了", NOW)
    assert Y.sync_one(conf_src("elsa-chat"), store=store, ctx=c, real=True).new == 3
    assert store.recent(source="elsa-chat", grep="刚问的")[0]["sender_actor"] == "alex"
    with pytest.raises(C.SourceError):
        L.poll(conf_src("elsa-chat"), {}, ctx(tmp_path))


# ---------------------------------------------------------------- Klasso conversation spool

def spool(tmp_path, cid, msgs, mtime=None):
    d = tmp_path / "convo_cal" / "klasso"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{cid}.json"
    p.write_text(json.dumps({"cid": cid, "msgs": msgs, "at": "x"}), encoding="utf-8")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def family_reg():
    r = CFG.registry()
    return replace(r, accounts=r.accounts + (CFG.Account("klasso_person", "person.me", "alex"),
                                             CFG.Account("klasso_person", "person.sam", "sam")))


def test_klasso_person_id_not_display_name(tmp_path, db):
    # Red if: display name Alex counts as us (must go by person id) / every family id counted as the source owner (Sam's words recorded as Alex's) /
    # unchanged conversations re-read every round / new messages missed / a broken file not retried after being skipped / an earlier preview not updated once full text arrives
    msgs = [{"id": "msg.1", "sender": "Ms. Morgan", "sender_id": "person.t", "created": "2026-12-10T22:38:00.000000", "text": "Next Tues"},
            {"id": "msg.2", "sender": "Alex", "sender_id": "person.me", "created": "2026-12-10T23:00:00", "text": "Thanks"},
            {"id": "msg.3", "sender": "Alex", "sender_id": "person.fake", "created": "2026-12-10T23:01:00", "text": "hi"},
            {"id": "msg.5", "sender": "Sam", "sender_id": "person.sam", "created": "2026-12-10T23:02:00", "text": "收到"}]
    spool(tmp_path, "conv.A", msgs, mtime=1_700_000_000)
    (tmp_path / "convo_cal" / "klasso" / "conv.B.json").write_text("{half", encoding="utf-8")
    s = conf_src("klasso")
    c = ctx(tmp_path, reg=family_reg())
    b = SS.poll(s, {}, c)
    by = {m.ext_id: m for m in b.msgs}
    assert by["msg.2"].sender_actor == "alex" and by["msg.3"].sender_actor is None and by["msg.1"].sender_actor is None
    assert by["msg.5"].sender_actor == "sam"
    assert by["msg.1"].sent_at == datetime(2026, 12, 10, 22, 38, tzinfo=timezone.utc) and by["msg.1"].thread == "conv.A"
    assert "conv.B.json" not in b.state["files"] and "1 conversation files" in b.note
    assert SS.poll(s, b.state, c).msgs == []
    spool(tmp_path, "conv.A", msgs + [{"id": "msg.4", "sender": "Ms. Morgan", "sender_id": "person.t",
                                        "created": "2026-12-11T01:00:00", "text": "Reminder"}], mtime=1_700_000_100)
    assert {m.ext_id for m in SS.poll(s, b.state, c).msgs} == {"msg.1", "msg.2", "msg.3", "msg.4", "msg.5"}
    store = MsgStore(db)
    assert Y.sync_one(s, store=store, ctx=c, real=True).new == 5
    assert store.recent(source="klasso", grep="Thanks")[0]["direction"] == "out"
    assert store.recent(source="klasso", grep="收到")[0]["direction"] == "in"
    msgs[0]["text"] = "Next Tuesday, December 15th is your conference"        # preview → full text
    spool(tmp_path, "conv.A", msgs, mtime=1_700_000_200)
    rep = Y.sync_one(s, store=store, ctx=c, real=True)
    assert (rep.new, rep.dup) == (0, 4)
    assert store.recent(source="klasso", grep="conference")[0]["ext_id"] == "msg.1"
    assert store.counts()["klasso"]["n"] == 5


def test_klasso_missing_spool_is_error(tmp_path):
    # Red if: klasso-watch not running (directory absent) is treated as no new messages
    with pytest.raises(C.SourceError, match="not at"):
        SS.poll(conf_src("klasso"), {}, ctx(tmp_path))
