# -*- coding: utf-8 -*-
"""Gmail watching split into three LangGraph graphs (gmail_flow: gmail-round / gmail-mail / gmail-defer): one path per conditional edge,
missing_edges == [], flowcharts reconciled with the manual; regression locks for side fixes:
- the Gmail fallback round overlapping a klasso-watch round (both past the ledger check) pushes once (atomic claim);
- notice mails for items klasso-watch pushed (item.x) are recognised from the ledger, no longer always sent once the grace period ends;
- notice mails are split per message and skipped only if every part was pushed (old + new / a correction after old text still goes out);
- crash after pushing, before marking seen, and the rerun model re-judges into another group → keep last round's recipients, ⛔ never another group;
- a registered teacher's reschedule mail: the summary's auto-created event yields to the conversation-calendar branch (none that day if the branch handled it → one event in the family calendar).
Fake IMAP / model / push / calendar / claim table throughout, no network. Red conditions are in each test's comment."""
from __future__ import annotations

import threading
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as GR
from gideon.msgentry import claims as C, flow as MF, ledger as L
from services.gmail_watch import gmail_flow as GF
from services.gmail_watch import watch as W
from services.gmail_watch.test_entry_replay import CONVID, SS_DATE, SS_MAIL_TEXT, SS_MSG, T_SS, _gmail, _ss_env
from services.gmail_watch.test_watch import CONF, TODAY, Env, msg, W as TW

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "design" / "gmail-watch-flow.md"
SS_FROM = "do-not-reply@notifications.klasso.example"
NEW_MSG = ("Reminder: tomorrow is Pajama Day for K2, please send your child in comfy pajamas and bring a stuffed animal "
           "from home if they like.")


def _block(conv: str, full: str, who: str = "Claire Morgan") -> str:
    return (f'"{who}: {full[:30]}..." "{full}" (https://app.klasso.example/messaging_app_redirect/c/{conv}/) View {who}’s Message ')


def _mail_flow(h, body, state=None, conf=None, **kw):
    raw = msg(h["message_id"], frm=h["from_addr"], subj=h["subject"], text=body["text"], date=h["date"])
    h, body = W.IM.parse_headers(raw), W.IM.parse_body(raw)
    e = kw.pop("env", None) or Env({})
    st = state if state is not None else {"sent": {}, "known": {}, "cal": {}, "seen_dom": {}, "defer": {}, "notes": {}}
    f = GF.MailFlow(W._Here(), h, body, conf or CONF, st, TODAY, c=None, classify=e.classify, web=e.web, push=e.push,
                    cal_write=e.cal_write, **kw)
    return f, e, st


def _hdr(mid="<m@x>", frm="a@shop.com", subj="Hi", date_="Sun, 1 Nov 2026 10:00:00 -0700"):
    return {"message_id": mid, "from_addr": frm, "subject": subj, "date": date_}


def _walk(f):
    try:
        return GR.trace(f.build(), {}, {"recursion_limit": GF.RECURSION})
    finally:
        f.cleanup()


# ================================================================ graph structure / manual

def _apps():
    f, _, _ = _mail_flow(_hdr(), {"text": "x"})
    d = GF.DeferFlow(W._Here(), {"defer": {}, "sent": {}}, lambda ts, ids=(): "down", lambda *a, **k: {})
    r = GF.RoundFlow(W._Here(), connect=None, classify=None, web=None, push=None, alert_push=None, cal_write=None,
                     state_path=Path("/nonexistent"), today=TODAY)
    return {GF.MAIL: f.build(), GF.DEFER: d.build(), GF.ROUND: r.build()}


def test_flowcharts_in_design_doc():
    # Red if: the graph changed (node added / removed, edge retargeted) and the mermaid in gmail-watch-flow.md did not follow
    for name, app in _apps().items():
        assert GR.doc_problem(app, DOC, name) is None, name


def test_every_conditional_edge_routed():
    # Red if: any conditional edge changes destination (continuing after failed bookkeeping, classifying own mail, pushing though Klasso covers it, pushing while someone else holds the claim,
    # falling back within the grace period, processing an unreadable body…)
    a = _apps()
    m, d, r = a[GF.MAIL], a[GF.DEFER], a[GF.ROUND]
    for node, want in (("invest_gate", {"end": "__end__", "resume": "cd_resume", "triage": "triage"}),
                       ("triage", {"end": "__end__", "classify": "classify"}),
                       ("classify", {"end": "__end__", "route": "route"}),
                       ("cal_decide", {"create": "write_cal", "suggest": "cal_check", "none": "summarize"}),
                       ("summarize", {"handled": "klasso_note", "defer": "defer", "push": "entry"}),
                       ("entry", {"end": "__end__", "claimed": "klasso_note", "pushed": "private"})):
        for go, dest in want.items():
            assert GR.route(m, node, {"go": go}) == dest, (node, go)
    for node, want in (("next_rec", {"more": "verdict", "done": "__end__"}),
                       ("verdict", {"handled": "handled", "pending": "next_rec", "down": "fb_cal"}),
                       ("fb_push", {"claimed": "handled", "busy": "next_rec", "pushed": "fb_private"})):
        for go, dest in want.items():
            assert GR.route(d, node, {"go": go}) == dest, (node, go)
    for node, want in (("connect", {"ok": "list_uids", "login": "login_fail", "fail": "fetch_fail"}),
                       ("list_uids", {"baseline": "__end__", "scan": "next_uid"}),
                       ("next_uid", {"more": "head", "done": "finish"}),
                       ("head", {"skip": "next_uid", "stop": "finish", "body": "body"}),
                       ("body", {"stop": "finish", "skip": "next_uid", "mail": "mail"}),
                       ("mail", {"next": "next_uid", "stop": "finish"})):
        for go, dest in want.items():
            assert GR.route(r, node, {"go": go}) == dest, (node, go)


# ---------------------------------------------------------------- one mail: walk every edge

def test_mail_graph_paths_cover_every_edge():
    # Red if: some conditional edge is taken by no case (a new branch is untested)
    paths = []
    f, _, _ = _mail_flow(_hdr(), {"text": "x"}, invest=lambda h, b: ("retry", 0))                       # bookkeeping failed
    paths.append(_walk(f)[1])
    st = {"sent": {"<m@x>": ["alex"]}, "cd_meta": {"<m@x>": {"child_sender": False}}, "known": {}, "cal": {}, "seen_dom": {}}
    f, _, _ = _mail_flow(_hdr(), {"text": "x"}, state=st, cal_diff=lambda *a, **k: "sent")                # only a confirm card left
    final, p = _walk(f)
    assert final["res"] == "pushed" and p == ["invest_gate", "cd_resume"]
    paths.append(p)
    f, _, _ = _mail_flow(_hdr(frm="alex@example.com"), {"text": "x"}, conf={**CONF, "self": {"addresses": ["alex@example.com"]}})
    final, p = _walk(f)                                                                                 # sent by self
    assert final["res"] == "skipped_self" and p == ["invest_gate", "triage"]
    paths.append(p)
    f, _, _ = _mail_flow(_hdr(), {"text": "x"}, env=Env({}, verdict={"kind": "ad"}))                    # ad
    final, p = _walk(f)
    assert final["res"] == "skipped_ad" and p[-1] == "classify"
    paths.append(p)
    hero = {"child_related": True, "child_group": "school",
            "calendar": {"action": "create", "confidence": "high", "title": "Hero Day", "date": "2026-11-13", "start": "08:30"}}
    f, e, _ = _mail_flow(_hdr(), {"text": "Hero Day is on 2026-11-13 at 08:30."}, env=Env({}, verdict=hero))   # write calendar → push
    final, p = _walk(f)
    assert final["res"] == "pushed" and "write_cal" in p and p[-4:] == ["entry", "private", "caldiff", "settle"] and len(e.cals) == 1
    paths.append(p)
    f, _, _ = _mail_flow(_hdr(), {"text": "x"}, env=Env({}, verdict={**hero, "calendar": {**hero["calendar"], "confidence": "low"}}))
    paths.append(_walk(f)[1])                                                                           # suggest adding to calendar
    gate = lambda ts, ids=(): "handled"
    f, e, _ = _mail_flow(_hdr(frm=SS_FROM), {"text": SS_MAIL_TEXT}, klasso=gate, now_ts=T_SS.timestamp())
    final, p = _walk(f)                                                                                 # Klasso covers it
    assert final["res"] == "skipped_klasso" and p[-2:] == ["summarize", "klasso_note"] and e.pushes == []
    paths.append(p)
    f, _, st = _mail_flow(_hdr(frm=SS_FROM), {"text": SS_MAIL_TEXT}, klasso=lambda ts, ids=(): "pending", now_ts=T_SS.timestamp())
    final, p = _walk(f)                                                                                 # wait for klasso-watch first
    assert final["res"] == "deferred" and p[-1] == "defer" and "<m@x>" in st["defer"]
    paths.append(p)
    cl, keys = C.MemoryClaims(), W.mail_claim_keys(SS_MAIL_TEXT)
    cl.claim(keys, owner="klasso-watch", rid="klasso-1")
    f, e, _ = _mail_flow(_hdr(frm=SS_FROM), {"text": SS_MAIL_TEXT}, klasso=lambda ts, ids=(): "down", now_ts=T_SS.timestamp(), claims=cl)
    final, p = _walk(f)                                                                                 # klasso-watch is pushing: check the outcome next round
    assert final["res"] == "retry" and p[-1] == "entry" and e.pushes == []
    cl.done(keys, owner="klasso-watch", rid="klasso-1")
    f, e, _ = _mail_flow(_hdr(frm=SS_FROM), {"text": SS_MAIL_TEXT}, klasso=lambda ts, ids=(): "down", now_ts=T_SS.timestamp(), claims=cl)
    final, p = _walk(f)                                                                                 # klasso-watch pushed it
    assert final["res"] == "skipped_klasso" and p[-2:] == ["entry", "klasso_note"] and e.pushes == []
    paths.append(p)
    contact = {"contact": [{"key": "t", "label": "老师", "emails": ["teacher@gmail.com"]}]}
    f, _, _ = _mail_flow(_hdr(frm="teacher@gmail.com"), {"text": "x"}, convo=contact, convo_branch=lambda h: None)
    final, p = _walk(f)                                                                                 # conversation-calendar branch not decided yet
    assert final["res"] == "retry" and p[-1] == "entry"
    paths.append(p)
    assert GR.missing_edges(_apps()[GF.MAIL], paths) == []


# ---------------------------------------------------------------- waiting for klasso-watch: walk every edge

def _defer_state(body=SS_MAIL_TEXT, **rec):
    return {"defer": {"<ss@x>": {"ts": T_SS.timestamp(), "ids": [CONVID], "title": "K2 喜报", "text": "摘要", "actors": ["group"],
                                 "rid": "gmail-ss", "images": [], "cal": None, "cal_line": "", "priv": "", "note": "", "body": body,
                                 "date_ok": True, **rec}}, "sent": {}, "notes": {}, "cal": {}}


def test_defer_graph_paths_cover_every_edge():
    # Red if: some conditional edge is taken by no case
    paths, pushes = [], []
    push = lambda t, b, r, i, s, a, **k: pushes.append(t) or {x: "succeeded" for x in a}
    for verdict, want in (("handled", "handled"), ("pending", "verdict")):
        d = GF.DeferFlow(W._Here(), _defer_state(), lambda ts, ids=(), v=verdict: v, push)
        final, p = GR.trace(d.build(), {})
        assert p[-2] == want
        paths.append(p)
    d = GF.DeferFlow(W._Here(), _defer_state(), lambda ts, ids=(): "down", push)
    final, p = GR.trace(d.build(), {})                                                                  # grace expired: fallback
    assert p == ["next_rec", "verdict", "fb_cal", "fb_push", "fb_private", "fb_caldiff", "fb_settle", "next_rec"] and pushes == ["K2 喜报"]
    paths.append(p)
    cl, keys = C.MemoryClaims(), W.mail_claim_keys(SS_MAIL_TEXT)
    cl.claim(keys, owner="klasso-watch", rid="klasso-1")
    st = _defer_state()
    d = GF.DeferFlow(W._Here(), st, lambda ts, ids=(): "down", push, claims=cl)
    final, p = GR.trace(d.build(), {})                                                                  # klasso-watch is pushing the same one: keep
    assert p[3:5] == ["fb_push", "next_rec"] and pushes == ["K2 喜报"] and "<ss@x>" in st["defer"] and d.left == 1
    cl.done(keys, owner="klasso-watch", rid="klasso-1")
    d = GF.DeferFlow(W._Here(), st, lambda ts, ids=(): "down", push, claims=cl)
    final, p = GR.trace(d.build(), {})                                                                  # it pushed: finish as covered
    assert p[3:5] == ["fb_push", "handled"] and pushes == ["K2 喜报"] and st["defer"] == {}
    paths.append(p)

    @__import__("contextlib").contextmanager
    def busy():
        raise L.LedgerBusy("lock busy")
        yield
    st = _defer_state()
    d = GF.DeferFlow(W._Here(), st, lambda ts, ids=(): "down", push, ledger=busy)
    final, p = GR.trace(d.build(), {})                                                                  # ledger busy: push next round
    assert p[3:5] == ["fb_push", "next_rec"] and d.left == 1 and "<ss@x>" in st["defer"]
    paths.append(p)
    assert GR.missing_edges(_apps()[GF.DEFER], paths) == []


# ---------------------------------------------------------------- one round: walk every edge

def test_round_graph_paths_cover_every_edge(tmp_path, monkeypatch):
    # Red if: some conditional edge is taken by no case (login expired / unreadable / baseline / skip seen / limit reached / body unreadable / body gone / retry stops)
    def walk(e, p, **kw):
        f = GF.RoundFlow(W._Here(), connect=kw.pop("connect", lambda: e.conn), classify=e.classify, web=e.web, push=e.push,
                         alert_push=e.alert_push, cal_write=e.cal_write, state_path=p, today=TODAY, conf=kw.pop("conf", CONF),
                         convo={}, **kw)
        try:
            return GR.trace(f.build(), {})
        finally:
            f.logout()
    paths = []
    e = Env({1: msg("<1@x>")})

    def login():
        raise W.IM.MailError("no", kind="login")

    def down():
        raise W.IM.MailError("net")
    for c, last in ((login, "login_fail"), (down, "fetch_fail")):
        final, p = walk(e, tmp_path / f"{last}.json", connect=c)
        assert p[-1] == last and final["rc"] == 1
        paths.append(p)
    pth = tmp_path / "s.json"
    final, p = walk(e, pth)                                                                             # first run builds the baseline
    assert p[-1] == "list_uids" and e.pushes == []
    paths.append(p)
    e.conn.mails.update({2: msg("<2@x>"), 3: msg("<3@x>")})
    final, p = walk(e, pth, conf={**CONF, "limits": {"max_per_run": 1}})                                # stop at the limit
    assert p[-2:] == ["head", "finish"] and len(e.pushes) == 1
    paths.append(p)
    st = W.load_state(pth)
    st["last_uid"] = 1
    W.save_state(pth, st)
    real_body = W.IM.fetch_body_any
    monkeypatch.setattr(W.IM, "fetch_body_any", lambda c, uid, h: {**real_body(c, uid, h), "gone": True})
    final, p = walk(e, pth)                                                                             # skip seen + body gone
    assert ["head", "next_uid"] == p[p.index("head"):p.index("head") + 2] and "mail" not in p
    paths.append(p)
    e.conn.mails[4] = msg("<4@x>")

    def body_err(c, uid, h):
        raise W.IM.MailError("all mail down")
    monkeypatch.setattr(W.IM, "fetch_body_any", body_err)
    final, p = walk(e, pth)                                                                             # body unreadable: stop and retry
    assert p[-2:] == ["body", "finish"] and final["rc"] == 1
    paths.append(p)
    monkeypatch.setattr(W.IM, "fetch_body_any", real_body)
    e.qwen = False
    final, p = walk(e, pth)                                                                             # model unavailable: retry stops
    assert p[-2:] == ["mail", "finish"] and final["rc"] == 1
    paths.append(p)
    e.qwen = True
    final, p = walk(e, pth)                                                                             # pushed: next mail
    assert "next_uid" in p[p.index("mail"):] and final["rc"] == 0
    paths.append(p)
    assert GR.missing_edges(_apps()[GF.ROUND], paths) == []


# ================================================================ regression locks for side fixes

def test_4bd320df_gmail_fallback_and_klasso_round_overlap_push_once():
    # Red if: the Gmail fallback round and a klasso-watch round overlap — both past the ledger check (both empty) — each pushes;
    # the two paths compute different claim keys (whole mail vs. API original)
    cl, lg, pushes = C.MemoryClaims(), L.memory_ledger(now=T_SS.timestamp() + 3600), []
    gate = threading.Barrier(2)
    assert W.mail_claim_keys(SS_MAIL_TEXT) == [C.body_event_key(CONVID, SS_MSG)]

    def meet():
        try:
            gate.wait(timeout=1)                             # both reach the push step before pushing (without a claim both would push)
        except threading.BrokenBarrierError:
            pass

    def gmail_push(t, b, r, i, s, a, **k):
        meet()
        pushes.append("gmail")
        return {x: "succeeded" for x in a}

    def klasso_push(t, b):
        meet()
        pushes.append("klasso")
        return True
    st = _defer_state()
    th = [threading.Thread(target=lambda: W.resolve_deferred(st, lambda ts, ids=(): "down", gmail_push, ledger=lg, claims=cl)),
          threading.Thread(target=lambda: MF.run({"source": "klasso-watch", "keys": [f"klasso.conv:{CONVID}", "klasso.msg:msg.1"],
                                                  "msg_keys": ["klasso.msg:msg.1"], "rid": "klasso-1",
                                                  "claims": [C.body_event_key(CONVID, SS_MSG)]},
                                                 base={"title": "K2 喜报", "text": "摘要"}, push=klasso_push, ledger=lg, claims=cl))]
    for t in th:
        t.start()
    for t in th:
        t.join()
    assert len(pushes) == 1
    W.resolve_deferred(st, lambda ts, ids=(): "down", gmail_push, ledger=lg, claims=cl)   # next round (if klasso-watch got it first, Gmail saw busy this round)
    assert len(pushes) == 1 and st["defer"] == {}           # both finished, still pushed once


def test_34b93c94_pushed_feed_item_mail_not_fallback(tmp_path):
    # Red if: an item klasso-watch already pushed (item.x) still gets its notice mail pushed as fallback once the grace period ends (items never recognised)
    item = "item.01ABCDEFGHJK"
    text = f'Klasso (https://app.klasso.example) Ms. Huber posted a new item https://app.klasso.example/item/{item}/ View Post'
    for pushed, want in ((True, 0), (False, 1)):
        lg = (lambda p=tmp_path / f"l{pushed}.json": L.open_ledger(p, now=T_SS.timestamp() + 1800))
        e, p = _ss_env(), tmp_path / f"g{pushed}.json"
        _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
        if pushed:
            with lg() as led:                                # recorded by the entry graph when klasso-watch pushed the item (entry_keys: klasso.item:<pushed item key>)
                led.mark(W.item_key(item), "pushed", by="klasso-watch")
        e.conn.mails[2] = msg("<ss-item@amazonses.com>", frm=SS_FROM, subj="New post from Ms. Huber", text=text, date=SS_DATE)
        _gmail(e, p, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg)          # grace period over
        assert len(e.pushes) == want, pushed


def test_34b93c94_item_seen_only_by_klasso_and_near_in_time():
    # Red if: the same key recorded by another source / a push days old (a later comment notice on the same item) counts as this mail pushed
    lg = L.memory_ledger(now=1_000_000)
    with lg() as led:
        led.mark(W.item_key("item.01ABCDEFGHJK"), "pushed", by="klasso-watch")
        assert W.mail_seen(led, "", ["item.01ABCDEFGHJK"], at=1_000_000 + 3600)
        assert not W.mail_seen(led, "", ["item.01ABCDEFGHJK"], at=1_000_000 + L.NEAR_S + 60)
        assert not W.mail_seen(led, "", ["item.01ZZZZZZZZZZ"], at=1_000_000)
        led.mark(W.item_key("item.01OTHERSRCXX"), "pushed", by="gmail-watch")
        assert not W.mail_seen(led, "", ["item.01OTHERSRCXX"], at=1_000_000)


@pytest.mark.parametrize("mail_text,want", [
    (_block(CONVID, SS_MSG), 0),                                            # exactly the pushed one: do not push
    (_block(CONVID, SS_MSG) + _block(CONVID, NEW_MSG), 1),                   # old + new: push (the new one)
    (_block(CONVID, SS_MSG + " Correction: the celebration is moved to Friday."), 1),   # correction appended to old text: push
    ('Klasso (https://app.klasso.example) something new without the usual quoting '
     f'https://app.klasso.example/messaging_app_redirect/c/{CONVID}/ ' + SS_MSG, 1),          # format not recognised: rather send
])
def test_f92d8093_mail_split_into_messages_every_one_must_be_pushed(tmp_path, mail_text, want):
    # Red if: a notice mail of a conversation is skipped whole as soon as one pushed part matches — new content swallowed (old + new, correction after old text)
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    with lg() as led:
        led.add_snips([SS_MSG], by="klasso", ref=CONVID)
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm=SS_FROM, subj="New Message from Claire Morgan",
                          text="Klasso (https://app.klasso.example) " + mail_text, date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg)
    assert len(e.pushes) == want


def test_f92d8093_segments_real_mail_with_inner_quotes():
    # Red if: a teacher message with paired quotes (an "Screen Free Week" challenge) is chopped at the quotes, unrecognised / second half lost
    full = ('Hello EXS Families,​\nThis year I would like to challenge our families with an "Screen Free Week" activity. '
            'Collect these photos over the break.​\nMs. Huber​')
    text = ('(https://app.klasso.example) \r\n"Ms. Huber: Hello EXS Families,​\r\n​\r\nThis week the Library was f..."\r\n'
            f'"{full}"\r\n (https://app.klasso.example/messaging_app_redirect/c/conv.01EXAMPLECONVERSATION00002/) \r\n View Ms. Huber’s Message\r\n'
            ' (https://app.klasso.example/app_redirect/account_settings) Notification Preferences |')
    assert W.mail_segments(text) == [("conv.01EXAMPLECONVERSATION00002", full)]


def test_6a33d64d_crash_after_push_rerun_keeps_first_recipients(tmp_path):
    # Red if: a mail from an unlisted sender is pushed to Alex, crash before marking seen; the second round's model re-judges school → the same mail also goes to the EXS group
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "other"})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="hello@newswimclub.ca", subj="Lesson change")
    real = e.push

    def push_then_crash(*a, **k):
        res = real(*a, **k)
        raise KeyboardInterrupt("process killed (push already delivered)")
    e.push = push_then_crash
    with pytest.raises(KeyboardInterrupt):
        e.run(p)
    assert [x[3] for x in e.pushes] == [["alex"]] and "<2@x>" not in W.load_state(p)["seen"]
    e.push, e.verdict = real, {"child_related": True, "child_group": "school"}     # rerun: the model re-judges as school
    assert e.run(p) == 0
    assert [x[3] for x in e.pushes] == [["alex"], ["alex"]] and e.pushes[0][2] == e.pushes[1][2]   # same request_id (executor replay)
    st = W.load_state(p)
    assert "<2@x>" in st["seen"] and st["route"] == {}


def test_22a5c84e_contact_reschedule_creates_only_convo_event():
    # Red if: for a registered teacher's explicit reschedule mail, the summary creates one at the new time as suggested and the conversation calendar then moves the old class → two in the family calendar
    contact = {"contact": [{"key": "piano", "label": "钢琴老师", "emails": ["teacher@gmail.com"]}]}
    verdict = {"child_related": True, "child_group": "course", "title": "钢琴课改到 12-20",
               "calendar": {"action": "create", "confidence": "high", "title": "钢琴课", "date": "2026-11-20", "start": "17:15"}}
    for days, writes in ((["2026-11-20"], 0), (["2026-11-27"], 1), (None, 1)):
        moved = {"done": ["钢琴课 11-13 改到 11-20 17:15"], "asks": [], "pend": [], "days": days, "label": "钢琴老师",
                 "source": "Gmail 线程"} if days else {"done": [], "asks": [], "pend": [], "days": []}
        f, e, st = _mail_flow(_hdr(frm="teacher@gmail.com", subj="Lesson moved"), {"text": "Can we move the lesson to Nov 20?"},
                              env=Env({}, verdict=verdict), conf={**CONF, "child": {"course": {"addresses": ["teacher@gmail.com"]}}},
                              convo=contact, convo_branch=lambda h, m=moved: m)
        final, p = _walk(f)
        assert final["res"] == "pushed" and len(e.pushes) == 1 and len(e.cals) == writes, days
        assert "write_cal" not in p                          # registered teacher's mail: the calendar decision is not written at the summary step
        if writes:
            assert W.CAL_DONE in e.pushes[0][1]
        else:
            assert W.CAL_DONE not in e.pushes[0][1] and "已改日历" in e.pushes[0][0]


def test_mail_entry_ledger_busy_is_retry_not_crash():
    # Red if: failing to get the ledger lock crashes the whole round (this mail should retry next round) / pushes without the ledger
    @__import__("contextlib").contextmanager
    def busy():
        raise L.LedgerBusy("lock busy")
        yield
    f, e, _ = _mail_flow(_hdr(), {"text": "x"}, ledger=busy)
    final, p = _walk(f)
    assert final["res"] == "retry" and e.pushes == []


# ================================================================ dev-review round 1 regression locks

def test_defer_claimed_after_fb_cal_does_not_write_calendar_twice():
    # Red if: fallback wrote the calendar first (fb_cal), the claim finds klasso-watch already pushed, switches to handled and writes again from the old cur.cal —
    # the successful one is taken as "already handled" (CAL_SEEN) and the group not told, a failed one is written again
    cl, keys, cals, pushes = C.MemoryClaims(), W.mail_claim_keys(SS_MAIL_TEXT), [], []
    cl.claim(keys, owner="klasso-watch", rid="klasso-1")
    cl.done(keys, owner="klasso-watch", rid="klasso-1")
    st = _defer_state(cal={"title": "Hero Day", "date": "2026-12-20", "start": "08:30"})
    d = GF.DeferFlow(W._Here(), st, lambda ts, ids=(): "down",
                     lambda t, b, r, i, s, a, **k: pushes.append((t, b)) or {x: "succeeded" for x in a},
                     cal_write=lambda v, rid: cals.append(rid) or ("succeeded", "ok"), today=date(2026, 12, 7), claims=cl)
    final, p = GR.trace(d.build(), {})
    assert p[2:5] == ["fb_cal", "fb_push", "handled"] and len(cals) == 1 and st["defer"] == {}
    assert len(pushes) == 1 and W.CAL_DONE in pushes[0][1]                  # the group gets only the calendar line, saying "written"


def test_round_hundreds_of_skipped_uids_no_recursion_limit(tmp_path):
    # Red if: every skipped UID in a round (seen / backfilled old mail) also takes 2 steps, hundreds hit recursion_limit → the round crashes, uidvalidity is not recorded, every later round crashes too
    e, pth = Env({1: msg("<1@x>")}), tmp_path / "s.json"
    e.run(pth)                                                                                          # first run builds the baseline
    for i in range(2, 452):
        e.conn.mails[i] = msg(f"<{i}@x>")
    st = W.load_state(pth)
    st["seen"] = [f"<{i}@x>" for i in range(2, 452)]
    W.save_state(pth, st)
    assert e.run(pth) == 0 and e.pushes == [] and W.load_state(pth)["last_uid"] == 451


def test_round_ledger_busy_outside_entry_is_retry_not_crash(tmp_path, monkeypatch):
    # Red if: ledger calls outside the entry graph (fallback check seen_mail / teacher mail marked seen) cannot get the lock → the exception leaves the whole graph and all later mail of the round is lost
    e, pth = Env({1: msg("<1@x>")}), tmp_path / "s.json"
    e.run(pth)
    e.conn.mails[2] = msg("<2@x>")

    def busy(*a, **k):
        raise L.LedgerBusy("lock busy")
    monkeypatch.setattr(TW, "handle_one", busy)                              # Env.run uses the copy test_watch loads by path
    assert e.run(pth) == 1 and e.pushes == []
    st = W.load_state(pth)
    assert st["last_uid"] == 1 and "2" in st["refetch"]                     # stop at this mail, retry next round


def test_defer_verdict_ledger_busy_keeps_record():
    # Red if: lock busy while checking the ledger → aborted by exception (or taken as not covered and pushed)
    class Gate:
        def __call__(self, ts, ids=()):
            return "down"

        def seen_mail(self, *a, **k):
            raise L.LedgerBusy("lock busy")
    pushes, st = [], _defer_state()
    d = GF.DeferFlow(W._Here(), st, Gate(), lambda *a, **k: pushes.append(a) or {})
    final, p = GR.trace(d.build(), {})
    assert p == ["next_rec", "verdict", "next_rec"] and pushes == [] and "<ss@x>" in st["defer"]


def test_cd_resume_done_drops_saved_route():
    # Red if: the path ending with only a confirm card does not clear state["route"] — --forget replaying the mail keeps the old recipients instead of re-routing
    st = {"sent": {"<m@x>": ["alex"]}, "cd_meta": {"<m@x>": {"child_sender": False}}, "known": {}, "cal": {}, "seen_dom": {},
          "route": {"<m@x>": ["alex"]}}
    f, _, _ = _mail_flow(_hdr(), {"text": "x"}, state=st, cal_diff=lambda *a, **k: "sent")
    final, p = _walk(f)
    assert final["res"] == "pushed" and p == ["invest_gate", "cd_resume"] and "<m@x>" not in st["route"]


# ================================================================ dev-review round 2 regression locks

def test_round_mark_seen_ledger_busy_still_advances(tmp_path, monkeypatch):
    # Red if: a teacher mail is fully handled (pushed) but the ledger is busy when recording "Gmail saw it" → the whole mail drops to retry, the UID does not advance, the next round reruns it
    @__import__("contextlib").contextmanager
    def busy():
        raise L.LedgerBusy("lock busy")
        yield
    e, pth = Env({1: msg("<1@x>")}), tmp_path / "s.json"
    e.run(pth)
    e.conn.mails[2] = msg("<2@x>", frm="teacher@gmail.com")
    monkeypatch.setattr(TW, "handle_one", lambda *a, **k: ("pushed", "已推"))
    contact = {"contact": [{"key": "t", "label": "老师", "emails": ["teacher@gmail.com"]}]}
    assert e.run(pth, ledger=busy, convo=contact) == 0
    assert W.load_state(pth)["last_uid"] == 2


class _Gate:
    def __init__(self, v="down"):
        self.v, self.claims, self.bodies = v, [], []

    def __call__(self, ts, ids=()):
        return self.v

    def note(self, ts, ids=()):
        return W.FALLBACK_NOTE

    def claim(self, ts, ids=()):
        self.claims.append(list(ids))

    def seen_mail(self, *a, **k):
        return False

    def fallback(self, text, ref="", at=None):
        self.bodies.append(text)


def test_entry_claimed_consumes_klasso_evidence():
    # Red if: the claim finds klasso-watch pushed the same one and finishes as covered but does not consume the time-window evidence — another mail in the window is "offset" by this message and not pushed
    cl, keys, g = C.MemoryClaims(), W.mail_claim_keys(SS_MAIL_TEXT), _Gate()
    cl.claim(keys, owner="klasso-watch", rid="klasso-1")
    cl.done(keys, owner="klasso-watch", rid="klasso-1")
    f, e, _ = _mail_flow(_hdr(frm=SS_FROM), {"text": SS_MAIL_TEXT}, klasso=g, now_ts=T_SS.timestamp(), claims=cl)
    final, p = _walk(f)
    assert final["res"] == "skipped_klasso" and e.pushes == [] and g.claims == [[CONVID]]


def test_defer_dup_resume_still_records_fallback_body():
    # Red if: the fallback pushed, crashed before finishing, and this round's entry graph dup completes it — the fallback body excerpt is not recorded, klasso-watch pushes it again when late
    lg, g, st = L.memory_ledger(now=T_SS.timestamp() + 3600), _Gate(), _defer_state()
    with lg() as led:
        led.mark("gmail.msg:<ss@x>", "pushed", by="gmail-watch")
    d = GF.DeferFlow(W._Here(), st, g, lambda *a, **k: {x: "succeeded" for x in a[5]}, ledger=lg)
    GR.trace(d.build(), {})
    assert g.bodies == [SS_MAIL_TEXT] and st["defer"] == {}


# ================================================================ dev-review round 3 regression locks

def test_mail_with_unkeyable_message_not_claimed_nor_seen():
    # Red if: a notice mail with A (pushed by klasso-watch) + a short B (no claim key) / an unrecognised part — only A is claimed, A pushed so the whole mail counts as covered, B lost;
    # same for the ledger check (the whole mail accepted once each conversation has one recognised part)
    a, short = _block(CONVID, SS_MSG), _block(CONVID, "No school tomorrow!")
    odd = f' "Claire Morgan sent a photo" (https://app.klasso.example/messaging_app_redirect/c/{CONVID}/) View Claire Morgan’s Message '
    assert W.mail_claim_keys(a) == [C.body_event_key(CONVID, SS_MSG)]
    assert W.mail_claim_keys(a + short) == [] and W.mail_claim_keys(a + odd) == []
    lg = L.memory_ledger(now=T_SS.timestamp())
    with lg() as led:
        led.add_body(SS_MSG, by="klasso", ref=CONVID)
        assert W.mail_seen(led, a, [CONVID], at=T_SS.timestamp())
        assert not W.mail_seen(led, a + odd, [CONVID], at=T_SS.timestamp())
    cl, keys = C.MemoryClaims(), W.mail_claim_keys(a)
    cl.claim(keys, owner="klasso-watch", rid="klasso-1")
    cl.done(keys, owner="klasso-watch", rid="klasso-1")
    f, e, _ = _mail_flow(_hdr(frm=SS_FROM), {"text": a + short}, klasso=lambda ts, ids=(): "down", now_ts=T_SS.timestamp(), claims=cl)
    final, p = _walk(f)
    assert final["res"] == "pushed" and len(e.pushes) == 1                  # B is in it: push the whole mail as fallback


def test_klasso_gate_claim_skips_empty_evidence():
    # Red if: the claim / ledger path has time-window evidence "" yet is pushed into ss_claimed (cap 500), squeezing out real evidence
    st = {"ss_claimed": ["sent:conv.x|a|1"]}
    g = GF.KlassoGate(W._Here(), st, {}, T_SS.timestamp(), 3600, L.memory_ledger())
    g.claim(T_SS.timestamp(), [CONVID, "item.01ABCDEFGHJK"])
    assert st["ss_claimed"] == ["sent:conv.x|a|1"]
