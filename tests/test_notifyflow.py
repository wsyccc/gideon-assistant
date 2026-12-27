# -*- coding: utf-8 -*-
"""Three notification-exit graphs: the main push graph PushFlow, the Feishu exit DeliverFlow, the public MCP alert AlertFlow.

One FG.route test per conditional edge (change an edge and one goes red); whole-graph runs over several cases, missing_edges == []; docs flowchart reconciliation;
each leftover bug fixed along the way has a regression lock ("Red if" in a comment = what goes red when the root cause returns). Fake Feishu / Bark / receipt store throughout, no network.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from gideon import lark_cards, notifycat, notifydeliver as ND, notifyfeishu as NF, notifyflow as PF
from gideon.adapters import flowgraph as FG
from gideon.connectors import notify
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from gideon.mcpgw import alertflow as AF
from gideon.mcpgw import cli as mcli
from gideon.mcpgw import killswitch as KS

DOC = Path(__file__).resolve().parents[1] / "docs/design/notify-flow.md"
ANCHOR = {"bot": "elsa", "message_id": "om_alex_q1", "thread_id": "omt_topic1", "root_id": "om_root1", "chat_id": "oc_p2p1"}
# Chinese by design: titles and bodies are family-facing push text.
LONG = "\n".join(f"Line {i}: a very long body that must be sent in parts. " * 3 for i in range(260))     # far beyond the 4000 chars of one message


def _api(msg="rejected"):
    e = FeishuError(msg)
    e.api = True
    return e


class Fs:
    """card / text / thread: ok / api (explicitly rejected) / net (outcome unknown); conts: ok / net; anchor: ok / gone."""

    def __init__(self, card="ok", text="ok", thread="ok", conts="ok", anchor="ok", chat=""):
        self.card, self.text, self.thread, self.conts, self.anchor, self.chat = card, text, thread, conts, anchor, chat
        self.log, self.urgents, self.cards = [], [], []

    def _go(self, mode, op, target, key, payload=None):
        if mode == "api":
            raise _api()
        if mode == "net":
            raise FeishuError("network error")
        if mode == "partial":                          # error after the connector's inner splitting sent the first message and one part
            e = FeishuError("timeout midway through the parts")
            e.partial = {"parts": [f"om_inner_{op}", "om_inner_2"]}
            raise e
        self.log.append((op, target, key))
        if payload is not None:
            self.cards.append(payload)
        return {"message_id": f"om_{len(self.log)}", "thread_id": ANCHOR["thread_id"] if target == ANCHOR["message_id"] else ""}

    def upload_image(self, data, name):
        return "img_1"

    def send_card(self, rid, card, *, key, id_type="open_id"):
        return self._go(self.card, "send_card", rid, key, card)

    def send_text(self, rid, text, *, key, id_type="open_id"):
        return self._go(self.text, "send_text", rid, key)

    def send_post(self, rid, title, blocks, *, key, id_type="open_id"):
        return self._go(self.text, "send_post", rid, key)

    def reply_card(self, mid, card, *, key, in_thread=True):
        return self._go(self.thread if mid == ANCHOR["message_id"] else self.card, "reply_card", mid, key, card)

    def reply_text(self, mid, text, *, key, in_thread=True):
        return self._go(self.thread if mid == ANCHOR["message_id"] else self.text, "reply_text", mid, key)

    def thread_parts(self, mid, items, *, key):
        if self.conts == "net":
            e = FeishuError("continuation timeout")
            e.partial = {"parts": [mid, "om_part2"]}
            raise e
        parts = [mid] + [f"{mid}_p{k}" for k in range(1, len(items) + 1)]
        return {"parts": parts, "readback": ["ok"] * len(parts)}

    def chat_mode(self, chat_id):
        return "p2p"

    def get_message_raw(self, mid, raw_card=False):
        if mid == ANCHOR["message_id"]:
            if self.anchor == "gone":
                return None
            return {"message_id": mid, "chat_id": ANCHOR["chat_id"], "sender": {"id": "ou_w_elsa", "id_type": "open_id"}}
        return {"message_id": mid, "chat_id": self.chat or ANCHOR["chat_id"], "thread_id": ANCHOR["thread_id"],
                "parent_id": ANCHOR["message_id"], "root_id": ANCHOR["root_id"], "msg_type": "text",
                "body": {"content": json.dumps({"text": "x"})}}

    def urgent(self, mid, ids, id_type="open_id"):
        self.urgents.append(mid)


def _reg():
    return N(principals=[N(kind="feishu", id="ou_w_elsa", actor="alex"), N(kind="feishu", id="ou_t_elsa", actor="sam")])


def _table(sys_chat=""):
    t = notifycat.load()
    bots = {**t.bots, "system": replace(t.bots["system"], alex_open_id="ou_w_sys", alex_union_id="", group_chat_id=sys_chat)}
    return replace(t, bots=bots)


def _deliver(cat_id, fs, tmp_path, table=None, body="正文", **kw):
    table = table or _table()
    return NF.deliver(table.categories[cat_id], table, title="标题", body=body, rid="r1", reg=_reg(), fs_for=lambda bot: fs,
                      sdir=tmp_path, sleep=lambda s: None, **kw)


def _trace_deliver(cat_id, fs, tmp_path, table=None, body="正文", **kw):
    table = table or _table()
    job = ND.Job(cat=table.categories[cat_id], table=table, title="标题", body=body, rid="r1", reg=_reg(),
                 fs_for=lambda bot: fs, sdir=tmp_path, now=lambda: 1_700_000_000, sleep=lambda s: None, **kw)
    final, path = FG.trace(ND.app(), {"job": job})
    return final, path, job


# ———— DeliverFlow: every conditional edge ————

def _job(cat_id="deals", **kw):
    t = _table()
    return ND.Job(cat=t.categories[cat_id], table=t, title="t", body="b", rid="r", reg=_reg(), **kw)


@pytest.mark.parametrize("src,state,dst", [
    ("precheck", {}, "prepare"), ("precheck", {"before": "x"}, "finish"),
    ("prepare", {}, "plan"), ("prepare", {"before": "x"}, "finish"),
    ("pick", {"leg": "chat"}, "chat"), ("pick", {"leg": "group"}, "group"), ("pick", {"leg": "thread"}, "anchor"),
    ("pick", {"leg": "dm"}, "dm"), ("pick", {"leg": "done"}, "close"),
    ("anchor", {"anchor": "ok"}, "thread"), ("anchor", {"anchor": "bad"}, "fallback"),
    ("thread", {"first": "sent"}, "conts"), ("thread", {"first": "rejected"}, "fallback"), ("thread", {"first": "unknown"}, "close"),
    ("thread", {"first": "partial"}, "post"), ("card", {"first": "partial"}, "post"), ("text", {"first": "partial"}, "post"),
    ("fallback", {"fb": "dup"}, "pick"), ("fallback", {"fb": "send"}, "dm"),
    ("card", {"first": "sent"}, "conts"), ("card", {"first": "rejected"}, "text"), ("card", {"first": "no_card"}, "text"),
    ("card", {"first": "unknown"}, "close"), ("card", {"first": "before"}, "finish"),
    ("text", {"first": "sent"}, "conts"), ("text", {"first": "unknown"}, "close"),
    ("post", {}, "pick"), ("post", {"unknown": "x"}, "close"),
])
def test_deliver_edges(src, state, dst):
    # Red if: this DeliverFlow edge's destination changes (e.g. rejected card no longer falls back to text, rejected reply no longer to DM, unknown outcome not ending in close)
    assert FG.route(ND.app(), src, state) == dst


def test_deliver_close_and_readback_edges():
    # Red if: verbatim relay skips readback / reads back on unknown outcome / urgent DM categories not expedited / dedicated chats expedited too
    app = ND.app()
    assert FG.route(app, "close", {"job": _job("shared.ops")}) == "readback"
    assert FG.route(app, "close", {"job": _job("shared.ops"), "unknown": "x"}) == "urgent"
    assert FG.route(app, "close", {"job": _job("checkin.failed")}) == "urgent"
    assert FG.route(app, "close", {"job": _job("deals")}) == "record"
    assert FG.route(app, "readback", {"job": _job("shared.ops")}) == "urgent"
    assert FG.route(app, "readback", {"job": _job("shared.accounts.notice")}) == "record"


# ———— DeliverFlow: whole graph ————

def test_deliver_whole_graph_covers_every_edge(tmp_path, monkeypatch):
    # Red if: a conditional edge is reached by no real path (a new branch untested / an unreachable edge)
    paths = []

    def run(cat_id, fs, **kw):
        d = tmp_path / str(len(paths))
        d.mkdir()
        final, path, job = _trace_deliver(cat_id, fs, d, **kw)
        paths.append(path)
        return final, path, job

    _, p, _ = run("deals", Fs())                                                  # DM card
    assert p == ["precheck", "prepare", "plan", "pick", "dm", "card", "conts", "post", "pick", "close", "record", "finish"]
    _, p, _ = run("deals", Fs(card="api"))                                        # card rejected → text
    assert "text" in p
    _, p, _ = run("klasso", Fs(chat=_table().categories["klasso"].chat_id))       # dedicated chat
    assert p[4] == "chat"
    _, p, _ = run("dispatch", Fs(), table=_table(sys_chat="oc_g"))                # group topic
    assert p[4] == "group"
    final, p, _ = run("deals", Fs(), reply_to=ANCHOR)                             # reply in the original topic
    assert p[4:7] == ["anchor", "thread", "conts"]
    _, p, job = run("deals", Fs(anchor="gone"), reply_to=ANCHOR)                  # original message gone → DM
    assert p[4:7] == ["anchor", "fallback", "dm"] and job.res.deliveries[0]["via"] == "dm(thread-fallback)"
    _, p, _ = run("deals", Fs(thread="api"), reply_to=ANCHOR)                     # reply rejected → DM
    assert p[5:7] == ["thread", "fallback"]
    _, p, job = run("deals", Fs(thread="api"), reply_to=ANCHOR, dm_dup=lambda a: {"dedup_of": "old"})   # DM already sent, found before falling back
    assert p[5:8] == ["thread", "fallback", "pick"] and job.res.deliveries == [] and job.res.deduped["dedup_of"] == "old"
    final, p, _ = run("deals", Fs(thread="net"), reply_to=ANCHOR)                 # reply outcome unknown
    assert final["unknown"] and p[-3:] == ["close", "record", "finish"]
    final, p, _ = run("deals", Fs(card="net"))                                    # card outcome unknown
    assert final["unknown"] and "text" not in p
    final, p, _ = run("deals", Fs(card="api", text="net"))                        # text outcome unknown
    assert final["unknown"] and p[-3:] == ["close", "record", "finish"]
    final, p, _ = run("shared.ops", Fs(card="api"))                               # verbatim card rejected, nothing sent → before
    assert final["before"] and p[-2:] == ["card", "finish"]
    _, p, _ = run("shared.ops", Fs())                                             # verbatim relay readback + urgent
    assert p[-4:] == ["readback", "urgent", "record", "finish"]
    _, p, _ = run("shared.accounts.notice", Fs())                                 # verbatim relay readback, not urgent
    assert p[-3:] == ["readback", "record", "finish"]
    _, p, _ = run("checkin.failed", Fs(conts="net"), body=LONG)                  # continuation unknown → stop, still urgent + register
    assert p[-5:] == ["post", "close", "urgent", "record", "finish"]
    final, p, _ = run("shared.ops", Fs(), body="x" * 10 + "\n```\n" + "y" * (NF.VERBATIM_LINE_MAX + 1) + "\n```")
    assert final["before"] and p == ["precheck", "finish"]                        # pre-send check fails
    monkeypatch.setattr(lark_cards, "card_for", lambda *a, **k: None)             # no card layout → text directly
    _, p, _ = run("deals", Fs())
    assert p[5:7] == ["card", "text"]
    monkeypatch.undo()

    def broken(bot):
        raise FeishuError("cannot get the secret")
    table = _table()
    job = ND.Job(cat=table.categories["deals"], table=table, title="t", body="b", rid="r", reg=_reg(), fs_for=broken,
                 sdir=tmp_path, now=lambda: 0, sleep=lambda s: None)
    final, p = FG.trace(ND.app(), {"job": job})                                   # preparation fails → before
    paths.append(p)
    assert final["before"] and p == ["precheck", "prepare", "finish"]
    final, p, job = run("klasso", Fs(card="partial", chat=_table().categories["klasso"].chat_id))   # first message unknown but partly recorded → post reads back
    assert final["unknown"] and p[5:8] == ["card", "post", "close"] and job.res.deliveries[0]["readback"]
    final, p, _ = run("deals", Fs(card="api", text="partial"))
    assert p[6:8] == ["text", "post"]
    final, p, job = run("deals", Fs(thread="partial"), reply_to=ANCHOR)
    assert p[5:7] == ["thread", "post"] and job.res.deliveries[0]["reply_to"] == ANCHOR["message_id"]
    assert FG.missing_edges(ND.app(), paths) == []


def test_deliver_mermaid_matches_doc():
    # Red if: DeliverFlow's structure changes without updating the docs flowchart
    assert FG.doc_problem(ND.app(), DOC, "notify-deliver") is None


# ———— continuation failure still expedites / registers / sends the Bark copy ————

def test_c9e892fa_cont_failure_still_urgent_and_records(tmp_path):
    # Red if (root cause): a continuation failure raises NotifyUnknown directly, skipping urgent and notify_ctx registration
    fs = Fs(conts="net")
    with pytest.raises(NF.NotifyUnknown) as ei:
        _deliver("checkin.failed", fs, tmp_path, body=LONG)
    first = ei.value.deliveries[0]["message_id"]
    assert fs.urgents == [first]                                                  # the delivered first message is still expedited
    ctx = json.loads((tmp_path / "notify_ctx.json").read_text())
    assert first in ctx and ctx[first]["category"] == "checkin.failed"           # topic context still registered
    assert ei.value.deliveries[0]["parts"] == [first, "om_part2"]                # continuation parts already sent are in the delivered list


class _Ctx:
    def __init__(self, receipts=(), rid="new"):
        self.request_id, self.now = rid, None
        self.receipts = list(receipts)
        self.store = N(recent_for_capability=lambda cap, since_iso: list(reversed(self.receipts)),
                       count_attempts=lambda *a, **k: 0, mark_attempt=lambda *a, **k: None)


@pytest.fixture
def push_env(monkeypatch, tmp_path):
    """owner_push end to end: real DeliverFlow + fake Feishu (fs), fake Bark (barks), plain-language gate passes through, not in a dispatch session."""
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    monkeypatch.setattr(notify.plainout, "gate", lambda body, **k: body)
    cur = notifycat.load                      # the repo-root conftest pins the master switch to bark; this tests the Feishu exit, so switch back to feishu
    monkeypatch.setattr(notifycat, "load", lambda d=None: replace(cur(d), mode="feishu"))
    env = N(fs=Fs(), barks=[], bark_ok=True)
    real = NF.deliver
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: real(*a, fs_for=lambda bot: env.fs, sdir=tmp_path, sleep=lambda s: None,
                                                            **{x: v for x, v in k.items() if x != "sleep"}))
    monkeypatch.setattr(notify, "send", lambda ctx, t, b, **k: env.barks.append((t, b)) or {"ok": env.bark_ok, "code": 200})
    return env


def test_c9e892fa_owner_push_still_bark_on_cont_failure(push_env):
    # Red if (root cause): Feishu delivers the first message, a continuation fails → the whole push raises unknown and the configured Bark copy is skipped
    push_env.fs = Fs(conts="net")
    with pytest.raises(RemoteOutcomeUnknown) as ei:
        notify.owner_push({"title": "打卡失败", "body": LONG, "category": "checkin.failed"}, _Ctx())
    assert len(push_env.barks) == 1 and "Bark copy accepted" in str(ei.value) and "do not re-run" in str(ei.value)


def test_unknown_with_nothing_delivered_skips_also_bark(push_env):
    # Red if: Bark is sent although Feishu confirmed nothing delivered (first message unknown): only the "first message delivered" case is opened up
    push_env.fs = Fs(card="net")
    with pytest.raises(RemoteOutcomeUnknown):
        notify.owner_push({"title": "打卡失败", "body": "x", "category": "checkin.failed"}, _Ctx())
    assert push_env.barks == []


# ———— rejected reply: dedup against DMs before falling back to DM ————

def _rec(rid, params, result, status="succeeded", phase=None):
    return N(request_id=rid, params=params, result=result, status=status, phase=phase)


def test_74d21c30_same_withdrawn_anchor_twice_dms_once(push_env):
    # Red if (root cause): dedup checks only the intended reply target, not DM receipts on the DM fallback → same text for one anchor DMs twice
    push_env.fs = Fs(anchor="gone")
    params = {"title": "撸毛 · 实时搜", "body": "搜到 3 条", "category": "deals", "reply_to": json.dumps(ANCHOR)}
    ctx = _Ctx(rid="r1")
    out1 = notify.owner_push(params, ctx)
    assert out1["deliveries"][0]["via"] == "dm(thread-fallback)"
    ctx2 = _Ctx([_rec("r1", params, out1)], rid="r2")
    out2 = notify.owner_push(params, ctx2)
    assert out2["deduped"] and out2["dedup_of"] == "r1" and out2["dedup_via"] == "dm"
    assert [op for op, *_ in push_env.fs.log] == ["send_card"]                    # only one DM sent
    assert notify.verify_push(params, out2, ctx2)[0]


def test_74d21c30_other_topic_reply_not_suppressed(push_env):
    # Red if: the pre-fallback dedup over-matches: last time was a reply in the topic (via=thread), so this DM ⛔ does not count as already sent
    push_env.fs = Fs(anchor="gone")
    params = {"title": "撸毛 · 实时搜", "body": "搜到 3 条", "category": "deals", "reply_to": json.dumps(ANCHOR)}
    prev = {"deliveries": [{"to": "alex", "via": "thread", "message_id": "om_t"}]}
    other = {**ANCHOR, "message_id": "om_other", "thread_id": "omt_other", "root_id": "om_other_root"}
    out = notify.owner_push(params, _Ctx([_rec("r0", {**params, "reply_to": json.dumps(other)}, prev)], rid="r2"))
    assert out["deliveries"][0]["via"] == "dm(thread-fallback)"


# ———— queued running receipts do not match across topics ————

def test_caf662be_running_receipt_other_topic_does_not_match():
    # Red if (root cause): _same_place treats a running receipt with reply_to and no delivery list as matching every destination
    other = {**ANCHOR, "message_id": "om_other", "thread_id": "omt_other", "root_id": "om_other_root"}
    p = {"title": "t", "body": "b", "reply_to": json.dumps(other)}
    running = _rec("q", p, None, status="running")
    assert PF._same_place(running, json.dumps(ANCHOR)) is False                  # queued for another topic ⛔ must not suppress this reply
    assert PF._same_place(running, "") is False                                   # nor ⛔ the DM
    assert PF._same_place(running, json.dumps(other)) is True                     # same topic still counts as duplicate
    unk = _rec("u", p, None, status="unknown")
    assert PF._same_place(unk, json.dumps(ANCHOR)) is True                        # unknown outcome is still assumed the same place (original semantics)


# ———— relay entry dedup is per category / running counts only if the handler was called ————

def test_90807504_plain_push_not_deduped_by_verbatim_dm(push_env):
    # Red if (cause 1): a normal notice is deduped by a relayed DM (shared.*) with the same title and body; the reverse direction was not isolated by category
    p_old = {"title": "磁盘满了", "body": "server 根分区 95%", "category": "shared.ops"}
    out = notify.owner_push({"title": "磁盘满了", "body": "server 根分区 95%", "category": "deals"},
                            _Ctx([_rec("v1", p_old, {"deliveries": [{"via": "dm", "message_id": "om_v"}]})]))
    assert not out.get("deduped") and out["channel"] == "feishu"


def test_90807504_verbatim_running_counts_only_after_effect():
    # Red if (cause 2): relay dedup skips all running receipts → process dies mid-send (phase=effect) and the same text is resent before the receipt recovers
    p = {"title": "t", "body": "b", "category": "shared.ops"}

    def ctx(phase):
        return _Ctx([_rec("old", p, None, status="running", phase=phase)])
    assert PF._recent_duplicate(ctx("effect"), "t", "b", category="shared.ops") is not None
    assert PF._recent_duplicate(ctx(None), "t", "b", category="shared.ops") is None        # still waiting for the send lock: does not count
    assert PF._recent_duplicate(ctx("prepare"), "t", "b", category="shared.ops") is None


# ———— dispatch card with 卡在 / 要你做 keeps body / evidence continuation lines ————

def test_a460850e_dispatch_card_keeps_evidence_lines(tmp_path):
    # Red if (root cause): the first dispatch card layout takes only the line prefixed "证据"; continuation lines of >1200 chars of evidence merged into the body are all lost
    ev = "\n".join(f"tests/test_x.py::case_{i} 通过,证据行 {i}" + "。" * 30 for i in range(30))
    assert len(ev) > NF.EV_INLINE
    fs = Fs()
    body = "卡在:pre-push 全量测试红\n要你做:看一眼哪条测试红\n另有一句说明"
    _deliver("dispatch", fs, tmp_path, table=_table(sys_chat="oc_g"), body=body, evidence=ev)
    blob = json.dumps(fs.cards[0], ensure_ascii=False)
    assert all(f"证据行 {i}" in blob for i in range(30)) and "另有一句说明" in blob


def test_a460850e_dispatch_card_plain_body_unchanged():
    # Red if: the layout without 卡在 / 要你做 changed too (body lines shown whole, evidence lines in the collapsible panel)
    c = lark_cards.dispatch_card("bl-12345678「修个 bug」verified", "第一行\n第二行\n证据:t1 绿")
    blob = json.dumps(c, ensure_ascii=False)
    assert "第一行\\n第二行" in blob and "t1 绿" in blob


# ———— PushFlow: every conditional edge + whole graph ————

@pytest.mark.parametrize("src,state,dst", [
    ("gate", {}, "dedup"), ("gate", {"err": BeforeEffectError("x")}, "finish"),
    ("dedup", {}, "session"), ("dedup", {"err": BeforeEffectError("x")}, "finish"),
    ("session", {"verdict": "dry_run"}, "finish"), ("session", {"verdict": "used"}, "finish"),
    ("session", {"verdict": "deduped"}, "finish"), ("session", {"verdict": "bark"}, "bark"),
    ("session", {"verdict": "feishu"}, "feishu"),
])
def test_push_edges(src, state, dst):
    # Red if: this PushFlow edge changes (e.g. session-gate dry-run still sends, dedup hit still sends)
    assert FG.route(PF.app(), src, state) == dst


def test_push_feishu_edges():
    # Red if: a pre-send Feishu failure does not fall back to Bark (bark_fallback set) / does without it / dedup hit still copies / delivered without copy / undelivered with copy
    t = notifycat.load()
    gm, deals, urg = t.categories["gmail"], t.categories["deals"], t.categories["checkin.failed"]
    app = PF.app()
    assert FG.route(app, "feishu", {"cat": gm, "feishu_err": "x"}) == "fallback"
    assert FG.route(app, "feishu", {"cat": deals, "feishu_err": "x"}) == "finish"
    assert FG.route(app, "feishu", {"cat": deals, "err": BeforeEffectError("x")}) == "finish"
    assert FG.route(app, "feishu", {"cat": urg, "out": {"deduped": True}, "res": NF.Result()}) == "finish"
    assert FG.route(app, "feishu", {"cat": urg, "res": NF.Result(), "out": {}}) == "also"
    assert FG.route(app, "feishu", {"cat": urg, "unknown": NF.NotifyUnknown("x", [{"message_id": "m"}])}) == "also"
    assert FG.route(app, "feishu", {"cat": urg, "unknown": NF.NotifyUnknown("x", [])}) == "finish"
    assert FG.route(app, "feishu", {"cat": deals, "res": NF.Result(), "out": {}}) == "finish"


def test_push_whole_graph_covers_every_edge(push_env, monkeypatch):
    # Red if: a PushFlow conditional edge is reached by no real call; or an exit's result / exception changes
    paths = []

    def go(params, ctx=None, exc=None):
        final, path = FG.trace(PF.app(), {"params": params, "ctx": ctx or _Ctx(), "bark": notify.send,
                                          "dedup": notify._recent_duplicate})
        paths.append(path)
        return final, path

    f, p = go({"title": "t", "category": "no-such-category"})
    assert isinstance(f["err"], BeforeEffectError) and p == ["gate", "finish"]
    f, p = go({"title": "t", "category": "deals", "reply_to": json.dumps(ANCHOR), "images": "not JSON"})
    assert isinstance(f["err"], BeforeEffectError) and p == ["gate", "dedup", "finish"]
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sess-1")
    f, p = go({"title": "t", "category": "deals"})
    assert "dry-run" in str(f["err"]) and p[-1] == "finish"
    used = _Ctx()
    used.store.count_attempts = lambda *a, **k: 1
    f, p = go({"title": "t", "category": "deals", "real": True}, used)
    assert "already did one real Bark push" in str(f["err"])
    monkeypatch.delenv(DISPATCH_SESSION_ENV)
    f, p = go({"title": "t", "body": "b"}, _Ctx([_rec("o", {"title": "t", "body": "b"}, {"ok": True})]))
    assert f["out"]["deduped"] and p == ["gate", "dedup", "session", "finish"]
    f, p = go({"title": "t", "body": "b"})                                         # no category: Bark directly
    assert p == ["gate", "dedup", "session", "bark", "finish"] and f["out"]["ok"]
    f, p = go({"title": "t", "body": "b", "category": "deals"})                    # Feishu, no copy
    assert p == ["gate", "dedup", "session", "feishu", "finish"] and f["out"]["channel"] == "feishu"
    f, p = go({"title": "t", "body": "b", "category": "checkin.failed"})           # Feishu + Bark copy
    assert p[-2:] == ["also", "finish"] and f["out"]["bark_ok"] is True
    push_env.fs = Fs(thread="api")
    f, p = go({"title": "t", "body": "b", "category": "deals", "reply_to": json.dumps(ANCHOR)},
              _Ctx([_rec("o", {"title": "t", "body": "b", "category": "deals"}, {"deliveries": [{"to": "alex", "via": "dm", "message_id": "m"}]})]))
    assert f["out"]["deduped"] and p[-2:] == ["feishu", "finish"]                  # reply rejected, DM found before fallback
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: (_ for _ in ()).throw(NF.NotifyBefore("cannot get the secret")))
    f, p = go({"title": "t", "body": "b", "category": "gmail"})                     # failed before sending → Bark fallback
    assert p[-2:] == ["fallback", "finish"] and f["out"]["channel"] == "bark-fallback"
    f, p = go({"title": "t", "body": "b", "category": "deals"})                     # failed before sending, no Bark fallback
    assert isinstance(f["err"], BeforeEffectError) and p[-2:] == ["feishu", "finish"]
    assert FG.missing_edges(PF.app(), paths) == []


def test_push_mermaid_matches_doc():
    # Red if: PushFlow's structure changes without updating the docs flowchart
    assert FG.doc_problem(PF.app(), DOC, "notify-push") is None


# ———— AlertFlow: every conditional edge + whole graph ————

@pytest.mark.parametrize("src,step,dst", [
    ("journal", "push", "push"), ("journal", "stale", "finish"), ("journal", "prepare", "prepare"),
    ("prepare", "card", "card"), ("prepare", "bark", "push"), ("prepare", "fail", "finish"),
    ("card", "sent", "finish"), ("card", "rejected", "push"), ("card", "fail", "finish"),
])
def test_alert_edges(src, step, dst):
    # Red if: an edge of the alert degradation chain changes (rejection no longer goes to push, Feishu unusable does not go to Bark, sends past the window)
    assert FG.route(AF.app(), src, {"step": step}) == dst


class _KFs:
    def token(self):
        return "t"


def test_alert_whole_graph_covers_every_edge(monkeypatch):
    # Red if: an alert graph edge is unreachable; or the card / push / Bark choice changes
    paths, pushes, cards = [], [], []
    monkeypatch.setattr(KS, "alex_target", lambda: (_KFs(), None))
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: cards.append(key) or "om")

    def push(t, b, cat, rid=None, force=False):
        pushes.append(cat)
        return "succeeded"

    def go(state=None, now=lambda: 10_000.0):
        final, path = FG.trace(AF.app(), {"title": "t", "body": "b", "rid": "r1", "state": dict(state or {}),
                                          "mark": lambda **f: None, "push": push, "now": now})
        paths.append(path)
        return final, path

    f, p = go()
    assert p == ["journal", "prepare", "card", "finish"] and cards == ["mcpgw-alert:r1"] and not f.get("err")
    f, p = go({"via": "push", "cat": KS.ALERT_BARK_CATEGORY})
    assert p == ["journal", "push", "finish"] and pushes[-1] == KS.ALERT_BARK_CATEGORY
    f, p = go({"card_at": 1.0})                                                   # past the Feishu dedup window: no resend
    assert p == ["journal", "finish"] and not f.get("err")
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: (_ for _ in ()).throw(_api()))
    f, p = go()                                                                   # card rejected → Feishu text DM category
    assert p == ["journal", "prepare", "card", "push", "finish"] and pushes[-1] == KS.ALERT_FALLBACK_CATEGORY
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: (_ for _ in ()).throw(FeishuError("timeout")))
    f, p = go()                                                                   # outcome unknown: raise, do not switch to push
    assert isinstance(f["err"], FeishuError) and p[-2:] == ["card", "finish"]
    monkeypatch.setattr(KS, "alex_target", lambda: (_ for _ in ()).throw(KeyError("x")))
    f, p = go()                                                                   # Feishu itself unusable → Bark only
    assert p == ["journal", "prepare", "push", "finish"] and pushes[-1] == KS.ALERT_BARK_CATEGORY
    f, p = go({"card_at": 9_000.0})                                               # a card may already have been sent: only keep trying the card → raise
    assert isinstance(f["err"], KeyError) and p == ["journal", "prepare", "finish"]
    assert FG.missing_edges(AF.app(), paths) == []


def test_alert_send_wrapper_raises_original_error(monkeypatch):
    # Red if: the thin shell swallows failures / changes the exception type (Alerter counts attempts from exceptions and retries later)
    monkeypatch.setattr(KS, "alex_target", lambda: (_KFs(), None))
    monkeypatch.setattr(KS, "send_card", lambda card, key, **k: (_ for _ in ()).throw(FeishuError("timeout")))
    with pytest.raises(FeishuError):
        mcli._alert_send("t", "b", "r1")


def test_alert_mermaid_matches_doc():
    # Red if: AlertFlow's structure changes without updating the docs flowchart
    assert FG.doc_problem(AF.app(), DOC, "mcpgw-alert") is None


# ———— review round 1 ————

def test_review1_partial_group_first_post_registers_topic_root(tmp_path):
    # Red if: post is skipped when the first message is unknown but sent (connector errors midway) — the group topic root is not registered and the next one opens a new topic
    fs = Fs(card="partial")
    with pytest.raises(NF.NotifyUnknown):
        _deliver("dispatch", fs, tmp_path, table=_table(sys_chat="oc_g"))
    threads = json.loads((tmp_path / "notify_threads.json").read_text())
    assert threads == {"system:" + _table().categories["dispatch"].thread: "om_inner_send_card"}


def test_review1_force_skips_fallback_dm_dedup(push_env):
    # Red if: with force=true (Alex explicitly resends) a rejected reply's pre-fallback dedup still swallows the DM
    push_env.fs = Fs(anchor="gone")
    params = {"title": "撸毛", "body": "搜到 3 条", "category": "deals", "reply_to": json.dumps(ANCHOR), "force": True}
    prev = {"deliveries": [{"to": "alex", "via": "dm(thread-fallback)", "message_id": "om_old"}]}
    out = notify.owner_push(params, _Ctx([_rec("r1", {k: v for k, v in params.items() if k != "force"}, prev)]))
    assert not out.get("deduped") and out["deliveries"][0]["via"] == "dm(thread-fallback)" and out["force"]


def test_review1_fallback_dedup_only_counts_real_dms(push_env):
    # Red if: the pre-fallback dedup counts group-topic / dedicated-chat / pure Bark receipts with the same text as "already DMed" and swallows this DM
    push_env.fs = Fs(anchor="gone")
    params = {"title": "撸毛", "body": "搜到 3 条", "category": "deals", "reply_to": json.dumps(ANCHOR)}
    olds = [_rec("g", {"title": "撸毛", "body": "搜到 3 条", "category": "dispatch"}, {"deliveries": [{"to": "group", "via": "group", "message_id": "om_g"}]}),
            _rec("c", {"title": "撸毛", "body": "搜到 3 条", "category": "exs"}, {"deliveries": [{"to": "chat", "via": "chat", "message_id": "om_c"}]}),
            _rec("b", {"title": "撸毛", "body": "搜到 3 条"}, {"ok": True, "code": 200})]
    out = notify.owner_push(params, _Ctx(olds))
    assert not out.get("deduped") and out["deliveries"][0]["via"] == "dm(thread-fallback)"


def test_review1_fallback_dedup_error_still_sends_and_records(tmp_path):
    # Red if: the pre-fallback dedup fails reading the receipt store → exception escapes the graph, no urgent, no notify_ctx registration
    def boom(actor):
        raise RuntimeError("store is locked")
    fs = Fs(anchor="gone")
    res = _deliver("deals", fs, tmp_path, reply_to=ANCHOR, dm_dup=boom)
    assert res.deliveries[0]["via"] == "dm(thread-fallback)"
    assert res.deliveries[0]["message_id"] in json.loads((tmp_path / "notify_ctx.json").read_text())


def test_review1_dispatch_evidence_prefix_lines_stay_in_evidence():
    # Red if: lines starting with "证据" such as 证据文件: / 证据见下 are moved into the body (they used to go to the evidence panel by prefix)
    c = lark_cards.dispatch_card("bl-12345678「修」blocked", "卡在:推不上去\n要你做:看一眼\n证据文件:/tmp/x.log\n证据见下\n第二行证据")
    els = json.dumps(c["elements"] if "elements" in c else c, ensure_ascii=False)
    body_md = [e for e in (c.get("body") or {}).get("elements", c.get("elements", [])) if e.get("tag") == "markdown"]
    assert not any("证据文件" in json.dumps(e, ensure_ascii=False) for e in body_md)
    assert "证据文件" in els and "第二行证据" in els


# ———— review round 2 ————

def test_review2_mcp_cli_import_does_not_load_langgraph():
    # Red if: mcpgw/cli.py imports alertflow (→ langgraph) at top level, so the `gideon-mcp kill` emergency stop depends on the graph library
    import subprocess
    import sys
    src = Path(__file__).resolve().parents[1] / "src"
    r = subprocess.run([sys.executable, "-c", "import sys, gideon.mcpgw.cli; print('langgraph' in sys.modules)"],
                       capture_output=True, text=True, env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin"}, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "False", r.stderr[-500:]


def test_review2_plain_bark_push_not_deduped_by_verbatim_dm(monkeypatch):
    # Red if: a category-less direct Bark push is deduped by a relayed DM (shared.*) with the same title and body (the fix above only covered categorised ones)
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    monkeypatch.setattr(notify.plainout, "gate", lambda body, **k: body)
    barks = []
    monkeypatch.setattr(notify, "send", lambda ctx, t, b, **k: barks.append(t) or {"ok": True, "code": 200})
    old = _rec("v1", {"title": "磁盘满了", "body": "95%", "category": "shared.ops"}, {"deliveries": [{"to": "alex", "via": "dm", "message_id": "m"}]})
    out = notify.owner_push({"title": "磁盘满了", "body": "95%"}, _Ctx([old]))
    assert not out.get("deduped") and barks == ["磁盘满了"]
