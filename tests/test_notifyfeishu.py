# -*- coding: utf-8 -*-
"""Lark outlet of notify.owner_push: bot / recipient / DM vs group thread / urgent / structured header / Bark fallback per category.

Fails if: system categories reach Sam; klasso skips Sam; urgent is not flagged; an unconfigured group drops silently;
the structured header lacks the source expert; a send error still falls back to Bark (double push); a notify_sam
category without bot passes. Fake Feishu throughout, no network.
Chinese titles / bodies / captions below are test inputs for family-facing pushes.
"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace as N

import pytest

from gideon import notifycat, notifyfeishu as NF
from gideon.connectors import notify
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import BeforeEffectError


class FakeFs:
    def __init__(self, app, fail_send=False, fail_urgent=False, cards=False):
        """cards=False: simulate Lark rejecting cards (api error); the outlet must fall back to text / post (older cases rely on this)."""
        self.app, self.fail_send, self.fail_urgent, self.cards = app, fail_send, fail_urgent, cards
        self.sent, self.replies, self.urgents, self.uploads, self.card_sends = [], [], [], 0, []

    def _card(self, kind, target, card):
        if self.fail_send or getattr(self, "card_net", False):
            raise FeishuError("network error")
        if not self.cards:
            e = FeishuError("card rejected")
            e.api = True
            raise e
        self.card_sends.append((kind, target, card))
        return {"message_id": f"om_card_{len(self.card_sends)}", "thread_id": ""}

    def send_card(self, rid, card, *, key, id_type="open_id"):
        return self._card("send", rid, card)

    def reply_card(self, mid, card, *, key, in_thread=True):
        return self._card("reply", mid, card)

    def _mid(self):
        return f"om_{self.app}_{len(self.sent) + len(self.replies)}"

    def send_text(self, rid, text, *, key, id_type="open_id"):
        if self.fail_send:
            raise FeishuError("network error")
        mid = self._mid()
        self.sent.append((rid, id_type, text, key))
        return {"message_id": mid, "thread_id": ""}

    def send_post(self, rid, title, blocks, *, key, id_type="open_id"):
        if self.fail_send:
            raise FeishuError("network error")
        mid = self._mid()
        self.sent.append((rid, id_type, blocks, key))
        return {"message_id": mid, "thread_id": ""}

    def reply_text(self, mid, text, *, key, in_thread=True):
        m = self._mid()
        self.replies.append((mid, text, key))
        return {"message_id": m, "thread_id": ""}

    def upload_image(self, data, name):
        self.uploads += 1
        return f"img_{self.uploads}"

    def get_message_raw(self, mid):
        """Readback: report the chat of a sent message from the send record; readback can be set to missing / error / another chat."""
        mode = getattr(self, "readback", "")
        if mode == "error":
            raise FeishuError("network error")
        if mode == "missing":
            return None
        chat = mode or next((rid for rid, idt, *_ in self.sent if idt == "chat_id"), "")
        chat = chat or next((t for k, t, _ in self.card_sends if k == "send"), "")
        return {"message_id": mid, "chat_id": chat}

    def urgent(self, mid, ids, id_type="open_id"):
        if self.fail_urgent:
            raise FeishuError("forbidden")
        self.urgents.append((mid, ids) if id_type == "open_id" else (mid, ids, id_type))


def _reg():
    return N(principals=[N(kind="feishu", id="ou_w_elsa", actor="alex"), N(kind="feishu", id="ou_t_elsa", actor="sam")])


# Mechanism for DMing two people (notify_sam / bark_fallback / per-person key): production now sends all child categories to
# the EXS family group and no category DMs Sam, but the mechanism stays configurable, so a synthetic category kid.dm
# (= the former klasso config) tests it instead of borrowing the production klasso category.
KID_DM = notifycat.Category(id="kid.dm", tier="daily", expert="gideon-calendar", feishu_to="group", thread="gideon-calendar",
                            also_bark=False, notify_sam=True, bark_level="active", title="child category DMing two people (test only)",
                            bot="elsa", kind="life", channel="feishu", bark_fallback=True)


def _table(sys_open="ou_w_sys", sys_chat="", elsa_chat="", sys_union=""):
    t = notifycat.load()
    bots = {"system": replace(t.bots["system"], alex_open_id=sys_open, alex_union_id=sys_union, group_chat_id=sys_chat),
            "elsa": replace(t.bots["elsa"], group_chat_id=elsa_chat)}
    return replace(t, bots=bots, categories={**t.categories, "kid.dm": KID_DM})


def _deliver(cat_id, tmp_path, table=None, fss=None, **kw):
    table = table or _table()
    fss = fss if fss is not None else {}
    return NF.deliver(table.categories[cat_id], table, title="标题", body="正文", rid="r1", reg=_reg(),
                      fs_for=lambda bot: fss.setdefault(bot.id, FakeFs(bot.id)), sdir=tmp_path, **kw), fss


def test_system_category_goes_only_to_alex_via_system_bot(tmp_path):
    res, fss = _deliver("dispatch", tmp_path, service="dispatch", evidence="bl-1 / relay log")
    assert [d["to"] for d in res.deliveries] == ["alex"] and "elsa" not in fss
    rid, idt, text, key = fss["system"].sent[0]
    assert rid == "ou_w_sys" and key == "r1:alex"          # uses the open_id under the system app, not Elsa's
    # structured header: source expert / category / service / evidence
    assert "来源专家:gideon-dev" in text and "分类:dispatch" in text and "服务:dispatch" in text and "证据:bl-1" in text


def test_notify_sam_category_goes_to_alex_and_sam_via_elsa_with_each_own_key(tmp_path):
    res, fss = _deliver("kid.dm", tmp_path)
    assert [d["to"] for d in res.deliveries] == ["alex", "sam"] and "system" not in fss
    assert [(s[0], s[3]) for s in fss["elsa"].sent] == [("ou_w_elsa", "r1:alex"), ("ou_t_elsa", "r1:sam")]


def test_only_limits_recipients(tmp_path):
    res, fss = _deliver("kid.dm", tmp_path, only=["sam"])
    assert [d["to"] for d in res.deliveries] == ["sam"]


def test_urgent_dm_gets_urgent_call_and_failure_does_not_fail_send(tmp_path):
    res, fss = _deliver("checkin.failed", tmp_path)
    assert fss["system"].urgents == [(res.deliveries[0]["message_id"], ["ou_w_sys"])] and res.urgent == "ok"
    res2, _ = _deliver("checkin.failed", tmp_path, fss={"system": FakeFs("system", fail_urgent=True)})
    assert res2.deliveries and res2.urgent.startswith("failed")


def test_group_category_without_chat_id_falls_back_to_dm_visibly(tmp_path):
    res, fss = _deliver("wifi.channel", tmp_path)
    assert res.fallback == "dm" and res.deliveries[0]["via"] == "dm(fallback)"


def test_group_thread_first_message_is_root_then_replies_in_thread(tmp_path):
    t = _table(sys_chat="oc_group")
    r1, fss = _deliver("dispatch", tmp_path, table=t)
    assert fss["system"].sent[0][:2] == ("oc_group", "chat_id") and r1.deliveries[0]["via"] == "group"
    root = r1.deliveries[0]["message_id"]
    r2, _ = _deliver("dispatch", tmp_path, table=t, fss=fss)
    assert fss["system"].replies[0][0] == root and r2.deliveries[0]["via"] == "group-reply"
    # another thread (wifi.channel -> gideon-hosts) gets a new root
    r3, _ = _deliver("wifi.channel", tmp_path, table=t, fss=fss)
    assert r3.deliveries[0]["via"] == "group" and len(fss["system"].replies) == 1


def test_missing_alex_open_id_for_system_bot_is_before_effect(tmp_path):
    with pytest.raises(NF.NotifyBefore):
        _deliver("dispatch", tmp_path, table=_table(sys_open=""))


def test_send_error_is_unknown_and_context_recorded(tmp_path):
    _deliver("kid.dm", tmp_path, service="klasso-watch", evidence="x")
    ctx = json.loads((tmp_path / "notify_ctx.json").read_text())
    assert {v["to"] for v in ctx.values()} == {"alex", "sam"} and all(v["expert"] == "gideon-calendar" for v in ctx.values())
    assert all(v["body"] == "正文" for v in ctx.values())   # body is stored in ctx; fails if _record drops body
    with pytest.raises(NF.NotifyUnknown):
        _deliver("dispatch", tmp_path, fss={"system": FakeFs("system", fail_send=True)})


def test_images_uploaded_once_and_sent_as_post(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"x")
    res, fss = _deliver("kid.dm", tmp_path, images=[(str(p), "南瓜")])
    assert fss["elsa"].uploads == 1
    blocks = fss["elsa"].sent[0][2]
    assert ("img", "img_1") in blocks and ("text", "图1:南瓜") in blocks and "来源专家" in blocks[0][1]


def test_post_body_has_no_duplicate_title_but_text_keeps_it(tmp_path):
    """post has its own title, so the first block omits 【title】; plain-text messages keep it."""
    p = tmp_path / "a.jpg"
    p.write_bytes(b"x")
    _, fss = _deliver("kid.dm", tmp_path, images=[(str(p), "南瓜")])
    blocks = fss["elsa"].sent[0][2]
    assert "【标题】" not in blocks[0][1] and "来源专家" in blocks[0][1]
    (tmp_path / "t").mkdir()
    _, fss2 = _deliver("kid.dm", tmp_path / "t")
    assert fss2["elsa"].sent[0][2].startswith("【标题】")


def test_notify_sam_requires_elsa_bot(tmp_path):
    # Fails if a notify_sam category without bot (= system) is accepted (system bot messaging Sam)
    src = notifycat._path(None).read_text(encoding="utf-8")
    bad = src + '\n[[category]]\nid = "kid.sys"\ntier = "daily"\nexpert = "gideon-calendar"\nkind = "system"\nfeishu_to = "dm"\nnotify_sam = true\n'
    (tmp_path / "notify.toml").write_text(bad, encoding="utf-8")
    with pytest.raises(notifycat.NotifyConfigError):
        notifycat.load(tmp_path)


# ---------------------------------------------------------------- owner_push handler

class _Ctx:
    store = None
    request_id = "rid-9"


def _patch_deliver(monkeypatch, result=None, exc=None):
    calls = []

    def fake(cat, table, **kw):
        calls.append((cat.id, kw))
        if exc:
            raise exc
        return result or NF.Result(deliveries=[{"to": "alex", "via": "dm", "message_id": "om_1", "thread_id": ""}])
    monkeypatch.setattr(NF, "deliver", fake)
    monkeypatch.setattr("gideon.config.registry", lambda: _reg())
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    return calls


def _bark(monkeypatch, ok=True):
    seen = []
    monkeypatch.setattr(notify, "send", lambda ctx, t, b, *, level="passive", group="gideon":
                        seen.append((t, level)) or {"ok": ok, "status": 200, "code": 200})
    return seen


def test_klasso_category_uses_feishu_even_while_global_mode_is_bark(monkeypatch):
    calls, bark = _patch_deliver(monkeypatch), _bark(monkeypatch)
    out = notify.owner_push({"title": "t", "body": "b", "category": "klasso", "service": "klasso-watch", "to": "alex",
                             "images": '[["/tmp/a.jpg", "x"]]'}, _Ctx())
    assert out["channel"] == "feishu" and bark == []
    cid, kw = calls[0]
    assert cid == "klasso" and kw["only"] == ["alex"] and kw["images"] == [("/tmp/a.jpg", "x")] and kw["rid"] == "rid-9"
    assert notify.verify_push({}, out, _Ctx())[0] is True


def test_bark_fallback_without_bark_response_is_unknown_not_failed(monkeypatch):
    # Fails if: Feishu fails before sending -> Bark fallback, the Bark request times out (no bark-server response, may have
    #          been accepted) but is recorded failed -> the caller re-pushes with a new id and Alex gets two; a rejection
    #          with a response stays failed
    from gideon.connectors._remote import RemoteOutcomeUnknown
    _patch_deliver(monkeypatch, exc=NF.NotifyBefore("secret unavailable"))
    monkeypatch.setattr(notify, "send", lambda ctx, t, b, **k: {"ok": False, "reason": "TimeoutError"})
    with pytest.raises(RemoteOutcomeUnknown):
        notify.owner_push({"title": "t", "category": "gmail"}, _Ctx())
    monkeypatch.setattr(notify, "send", lambda ctx, t, b, **k: {"ok": False, "status": 400, "reason": "rejected"})
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "category": "gmail"}, _Ctx())
    for status in (202, 408, 500, 502, 503, 504):    # 5xx / 408 / other 2xx: may have been accepted -> unknown (same rule for direct and fallback paths)
        monkeypatch.setattr(notify, "send", lambda ctx, t, b, **k: {"ok": False, "status": status, "reason": "x"})
        with pytest.raises(RemoteOutcomeUnknown):
            notify.owner_push({"title": "t", "category": "gmail"}, _Ctx())
        with pytest.raises(RemoteOutcomeUnknown):
            notify.owner_push({"title": "t2", "category": "dispatch"}, _Ctx())


def test_dispatch_category_stays_on_bark_while_global_mode_is_bark(monkeypatch):
    calls, bark = _patch_deliver(monkeypatch), _bark(monkeypatch)
    out = notify.owner_push({"title": "t", "category": "dispatch"}, _Ctx())
    assert calls == [] and bark and out.get("channel") != "feishu"


def test_before_effect_with_fallback_goes_to_bark_text_otherwise_refuses(monkeypatch):
    _patch_deliver(monkeypatch, exc=NF.NotifyBefore("secret unavailable"))
    bark = _bark(monkeypatch)
    out = notify.owner_push({"title": "t", "category": "gmail"}, _Ctx())       # bark_fallback = true (non-child email, Alex only)
    assert out["channel"] == "bark-fallback" and len(bark) == 1 and "secret unavailable" in out["feishu_error"]
    # in global feishu mode a category without bark_fallback is refused, no Bark fallback
    t = notifycat.load()
    monkeypatch.setattr(notifycat, "load", lambda d=None: replace(t, mode="feishu"))
    bark.clear()
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "category": "dispatch"}, _Ctx())
    assert bark == []


def test_send_unknown_is_unknown_and_never_falls_back_to_bark(monkeypatch):
    from gideon.connectors._remote import RemoteOutcomeUnknown
    _patch_deliver(monkeypatch, exc=NF.NotifyUnknown("network", [{"to": "alex"}]))
    bark = _bark(monkeypatch)
    with pytest.raises(RemoteOutcomeUnknown):
        notify.owner_push({"title": "t", "category": "klasso"}, _Ctx())
    assert bark == []


def test_also_bark_urgent_sends_both_and_bark_failure_keeps_feishu_ok(monkeypatch):
    t = notifycat.load()
    monkeypatch.setattr(notifycat, "load", lambda d=None: replace(t, mode="feishu"))
    _patch_deliver(monkeypatch)
    bark = _bark(monkeypatch, ok=False)
    out = notify.owner_push({"title": "t", "category": "checkin.failed"}, _Ctx())
    assert out["ok"] and out["bark_ok"] is False and bark == [("t", "timeSensitive")]


def test_verify_requires_message_ids():
    assert notify.verify_push({}, {"ok": True, "channel": "feishu", "deliveries": [{"message_id": ""}]}, _Ctx())[0] is False
    assert notify.verify_push({}, {"ok": True, "channel": "feishu", "deliveries": []}, _Ctx())[0] is False


def test_dedup_distinguishes_recipient():
    # Fails if, after exs goes to Alex, Sam's copy with the same title/body is swallowed by the 24h dedup
    r = N(request_id="old", status="succeeded", result={}, params={"title": "t", "body": "", "to": "alex"})
    ctx = N(store=N(recent_for_capability=lambda *a, **k: [r]), request_id="new", now=None)
    assert notify._recent_duplicate(ctx, "t", "", "sam") is None
    assert notify._recent_duplicate(ctx, "t", "", "alex") is r


def test_system_bot_prefers_union_id_for_send_and_urgent(tmp_path):
    fss = {"system": FakeFs("system"), "elsa": FakeFs("elsa")}
    res, _ = _deliver("checkin.failed", tmp_path, table=_table(sys_open="", sys_union="on_w"), fss=fss)
    assert fss["system"].sent[0][:2] == ("on_w", "union_id") and res.urgent == "ok"
    assert fss["system"].urgents == [(res.deliveries[0]["message_id"], ["on_w"], "union_id")]


def test_card_sent_when_accepted_no_text_duplicate(tmp_path):
    """Category card accepted -> exactly one interactive card, no extra text; message_id recorded in deliveries."""
    fss = {"elsa": FakeFs("elsa", cards=True)}
    res, _ = _deliver("kid.dm", tmp_path, fss=fss, service="klasso-watch")
    f = fss["elsa"]
    assert not f.sent and len(f.card_sends) == 2 and [d["message_id"] for d in res.deliveries] == ["om_card_1", "om_card_2"]
    kind, target, card = f.card_sends[0]
    assert card["schema"] == "2.0" and card["header"]["title"]["content"] == "标题"


def test_card_with_images_carries_image_keys(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"x")
    fss = {"elsa": FakeFs("elsa", cards=True)}
    _deliver("kid.dm", tmp_path, fss=fss, images=[(str(p), "南瓜")])
    f = fss["elsa"]
    assert f.uploads == 1 and not f.sent
    assert '"img_key": "img_1"' in json.dumps(f.card_sends[0][2], ensure_ascii=False) and "南瓜" in json.dumps(f.card_sends[0][2], ensure_ascii=False)


def test_card_network_error_is_unknown_not_resent_as_text(tmp_path):
    """Network error on the card step = outcome unknown: never resend in another format (duplicate); raise NotifyUnknown."""
    fss = {"elsa": FakeFs("elsa", cards=True)}
    fss["elsa"].card_net = True          # only the card step loses network while text works: falling back to text would duplicate
    with pytest.raises(NF.NotifyUnknown):
        _deliver("kid.dm", tmp_path, fss=fss)
    assert not fss["elsa"].sent


# ---------------------------------------------------------------- dedicated groups (EXS -> the EXS family group)

EXS_CHAT = "oc_example_family_group"


def test_production_exs_goes_to_exs_group_not_dm_and_ops_alert_stays_alex_only():
    # Fails if the exs category has no dedicated group / the group id differs from the EXS group bound in the school
    # cache / it still sends to Sam; or portal-watch alerts (klasso.ops) are changed to go to family
    import tomllib
    t = notifycat.load()
    exs = t.categories["exs"]
    groups = tomllib.loads((notifycat.REPO_ROOT / "config" / "school_cache.toml").read_text(encoding="utf-8"))["group"]
    assert exs.chat_id == EXS_CHAT and EXS_CHAT in [g["chat_id"] for g in groups]
    assert exs.bot == "elsa" and not exs.notify_sam and not exs.also_bark and not exs.bark_fallback
    ops = t.categories["klasso.ops"]
    assert ops.bot == "system" and not ops.notify_sam and not ops.chat_id


def test_chat_category_posts_once_into_chat_and_reads_back(tmp_path):
    # Fails if Alex / Sam are still DMed; to=alex falls back to DM; no readback; sent to a "Gideon" group thread
    for only in ((), ["alex"], ["sam"]):
        d = tmp_path / str(len(only) and only[0])
        d.mkdir()
        res, fss = _deliver("exs", d, table=_table(elsa_chat="oc_gideon"), only=only)
        assert [(x["to"], x["via"], x["readback"], x["chat_id"]) for x in res.deliveries] == [("chat", "chat", "ok", EXS_CHAT)]
        assert [(s[0], s[1], s[3]) for s in fss["elsa"].sent] == [(EXS_CHAT, "chat_id", "r1:chat")]
        assert fss["elsa"].replies == [] and not (d / "notify_threads.json").exists()
    # the card path also goes to the EXS group and is read back
    fs = FakeFs("elsa", cards=True)
    res, _ = _deliver("exs", tmp_path, fss={"elsa": fs})
    assert fs.card_sends[0][:2] == ("send", EXS_CHAT) and res.deliveries[0]["readback"] == "ok"


def test_chat_category_does_not_need_open_ids(tmp_path):
    # Fails if dedicated-group categories still look up Alex / Sam open_ids (refusing when missing)
    table = _table()
    res = NF.deliver(table.categories["exs"], table, title="t", body="b", rid="r1", reg=N(principals=[]),
                     fs_for=lambda bot: FakeFs(bot.id), sdir=tmp_path)
    assert res.deliveries[0]["readback"] == "ok"


@pytest.mark.parametrize("mode,want", [("missing", "missing"), ("error", "error:FeishuError"), ("oc_other", "wrong-chat:oc_other")])
def test_chat_readback_mismatch_makes_verify_fail(tmp_path, mode, want):
    # Fails if a missing readback / wrong chat still reports succeeded, or a readback error propagates (the message may be sent; should be unknown, not re-run)
    fs = FakeFs("elsa")
    fs.readback = mode
    res, _ = _deliver("exs", tmp_path, fss={"elsa": fs})
    assert res.deliveries[0]["readback"] == want
    out = {"ok": True, "channel": "feishu", **res.as_dict()}
    ok, ev = notify.verify_push({}, out, _Ctx())
    assert ok is False and ev["readback"] == [want]
    fs2 = FakeFs("elsa")
    res2, _ = _deliver("exs", tmp_path, fss={"elsa": fs2})
    assert notify.verify_push({}, {"ok": True, "channel": "feishu", **res2.as_dict()}, _Ctx())[0] is True


@pytest.mark.parametrize("extra", ['notify_sam = true\n', 'also_bark = true\n', 'bark_fallback = true\n', 'BADCHAT'])
def test_chat_id_config_validation(tmp_path, extra):
    # Fails if dedicated-group categories can set notify_sam / also_bark (extra DM / Bark) / bark_fallback (a Bark
    # fallback would look like group delivery and mark announcements read); or a chat_id not starting with oc_ passes
    src = notifycat._path(None).read_text(encoding="utf-8")
    key = f'chat_id = "{EXS_CHAT}"\n'
    assert key in src
    bad = src.replace(key, 'chat_id = "ou_x"\n' if extra == "BADCHAT" else key + extra, 1)
    (tmp_path / "notify.toml").write_text(bad, encoding="utf-8")
    with pytest.raises(notifycat.NotifyConfigError):
        notifycat.load(tmp_path)


def test_chat_category_before_effect_failure_is_failed_not_bark(monkeypatch):
    # Group send failing before anything went out (no secret) must be failed (exs-watch keeps it unread and retries),
    # never a Bark push to Alex posing as delivered. Fails if exs gets bark_fallback again
    _patch_deliver(monkeypatch, exc=NF.NotifyBefore("secret unavailable"))
    bark = _bark(monkeypatch)
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "category": "exs"}, _Ctx())
    assert bark == []


def test_mail_meta_recorded_structured_in_notify_ctx(tmp_path):
    # Fails if the source email's sender / Message-ID are not stored as structured notify_ctx fields (only in the body,
    # which the model may rewrite) -> "reply for me" in Elsa's thread cannot find the email. Both the group route
    # (gmail.course-style chat_id) and the DM route must record it.
    mail = NF.parse_mail('{"from_addr": "jamie@x.com", "message_id": "<a@b>", "subject": "Makeup", "evil": "x"}')
    assert mail == {"from_addr": "jamie@x.com", "message_id": "<a@b>", "subject": "Makeup"}
    res, _ = _deliver("exs", tmp_path, mail=mail)
    ctx = json.loads((tmp_path / "notify_ctx.json").read_text())
    assert ctx[res.deliveries[0]["message_id"]]["mail"] == mail
    d = tmp_path / "dm"
    d.mkdir()
    res, _ = _deliver("kid.dm", d, mail=mail)
    ctx = json.loads((d / "notify_ctx.json").read_text())
    assert all(ctx[x["message_id"]]["mail"] == mail for x in res.deliveries)


@pytest.mark.parametrize("raw", ["", "not json", "[1]", '{"from_addr": "a@b.com, c@d.com"}', '{"message_id": "no-brackets"}',
                                 '{"subject": "only subject"}'])
def test_parse_mail_drops_garbage(raw):
    # Fails if multiple recipients / non-Message-ID values reach notify_ctx (downstream uses them as to / in_reply_to)
    assert NF.parse_mail(raw) == {}


def test_owner_push_passes_mail_param_to_deliver(monkeypatch):
    # Fails if notify.owner_push does not pass the mail param to deliver (it would never reach notify_ctx)
    calls, _ = _patch_deliver(monkeypatch), _bark(monkeypatch)
    notify.owner_push({"title": "t", "body": "b", "category": "klasso", "mail": '{"from_addr": "m@x.com"}'}, _Ctx())
    assert calls[0][1]["mail"] == {"from_addr": "m@x.com"}


SS_CONV = "conv.01M3SYH8EBDD76BBW2KA4NJNQ4"
SS_TID = "person.00000000-0000-4000-8000-000000000002"


def test_klasso_target_recorded_structured_in_notify_ctx(tmp_path):
    # Fails if the Klasso conversation / teacher are not structured notify_ctx fields -> "reply to the teacher" in the thread cannot find the conversation
    ss = NF.parse_klasso(f'{{"conv_id": "{SS_CONV}", "teacher": " Claire  Morgan ", "teacher_id": "{SS_TID}", "evil": 1}}')
    assert ss == {"conv_id": SS_CONV, "teacher": "Claire Morgan", "teacher_id": SS_TID}
    res, _ = _deliver("exs", tmp_path, klasso=ss)
    ctx = json.loads((tmp_path / "notify_ctx.json").read_text())
    assert ctx[res.deliveries[0]["message_id"]]["klasso"] == ss


@pytest.mark.parametrize("raw", ["", "nope", "[1]", '{"teacher": "x"}', '{"conv_id": "conv.x"}', '{"conv_id": "1a2b3c4d5e6f"}'])
def test_parse_klasso_drops_garbage(raw):
    # Fails if a value that is not a conversation id reaches notify_ctx (downstream would message it)
    assert NF.parse_klasso(raw) == {}


def test_owner_push_passes_klasso_param_to_deliver(monkeypatch):
    # Fails if notify.owner_push does not pass the klasso param to deliver
    calls, _ = _patch_deliver(monkeypatch), _bark(monkeypatch)
    notify.owner_push({"title": "t", "body": "b", "category": "klasso", "klasso": f'{{"conv_id": "{SS_CONV}"}}'}, _Ctx())
    assert calls[0][1]["klasso"] == {"conv_id": SS_CONV}


# ---------------------------------------------------------------- notification kind
# Design decision: everyday reminders always go via Elsa; "Gideon System" only sends security / software / failures.

LIFE_MUST = ("tesla.charge", "checkin.ok", "idle", "klasso", "exs", "school", "gmail", "gmail.child", "gmail.course", "face.enroll")
SYSTEM_MUST = ("checkin.failed", "phone.offline", "netsec.risk", "netsec.minor", "swscan.risk", "mcpgw.alert", "mcpgw.alert.bark",
               "host.overheat", "service.silent", "dispatch", "dev.session", "klasso.ops", "muse.down", "calendar.issue")


def test_every_production_category_has_kind_and_bot_matches_kind():
    # Fails if a production category lacks kind / bot disagrees with kind (charging reminders back on the system bot);
    # tesla.charge / checkin.ok revert to system; security / failure categories switched to Elsa
    t = notifycat.load()
    for c in t.categories.values():
        assert c.kind in notifycat.KIND_BOT and c.bot == notifycat.KIND_BOT[c.kind], c.id
    assert {i: t.categories[i].kind for i in LIFE_MUST} == dict.fromkeys(LIFE_MUST, "life")
    assert {i: t.categories[i].kind for i in SYSTEM_MUST} == dict.fromkeys(SYSTEM_MUST, "system")
    assert t.categories["tesla.charge"].bark_level == "active"     # must ring (not passive in Bark mode)


@pytest.mark.parametrize("kind_bot", ["", 'kind = "life"\n', 'kind = "life"\nbot = "system"\n', 'kind = "system"\nbot = "elsa"\n',
                                      'kind = "ops"\n', 'kind = ["life"]\n', 'kind = { a = 1 }\n'])
def test_category_kind_required_and_must_match_bot(tmp_path, kind_bot):
    # Fails if kind as array / table raises TypeError instead of a config error; a new category without kind loads; life+system / system+elsa pass; a misspelt kind passes
    src = notifycat._path(None).read_text(encoding="utf-8")
    bad = src + '\n[[category]]\nid = "new.x"\ntier = "daily"\nexpert = "gideon-dev"\n' + kind_bot + 'feishu_to = "dm"\n'
    (tmp_path / "notify.toml").write_text(bad, encoding="utf-8")
    with pytest.raises(notifycat.NotifyConfigError, match="kind"):
        notifycat.load(tmp_path)


def test_category_with_matching_kind_loads(tmp_path):
    # Fails if validation is inverted / too strict and valid categories (life + elsa, system without bot) are rejected
    src = notifycat._path(None).read_text(encoding="utf-8")
    ok = src + ('\n[[category]]\nid = "new.l"\ntier = "daily"\nexpert = "gideon-dev"\nkind = "life"\nbot = "elsa"\nfeishu_to = "dm"\n'
                '\n[[category]]\nid = "new.s"\ntier = "daily"\nexpert = "gideon-dev"\nkind = "system"\nfeishu_to = "dm"\n')
    (tmp_path / "notify.toml").write_text(ok, encoding="utf-8")
    t = notifycat.load(tmp_path)
    assert (t.categories["new.l"].bot, t.categories["new.s"].bot) == ("elsa", "system")


@pytest.mark.parametrize("cid", ["tesla.charge", "checkin.ok"])
def test_life_reminders_go_to_alex_dm_via_elsa_only(tmp_path, cid):
    # Fails if charging / check-in success go via the system bot again; reach Sam; or checkin.ok without an Elsa group id drops silently instead of DMing Alex
    res, fss = _deliver(cid, tmp_path)
    assert "system" not in fss and [d["to"] for d in res.deliveries] == ["alex"]
    assert [(s[0], s[3]) for s in fss["elsa"].sent] == [("ou_w_elsa", "r1:alex")]
    assert res.fallback == ("dm" if cid == "checkin.ok" else "")


# ---------------------------------------------------------------- evidence screenshot snapshots
# Pushers (check-in etc.) hand over this run's screenshots (evidence_files); the outlet copies read-only snapshots +
# sha256 into notify_ctx; the system bot only trusts screenshots whose hash matches.

def _shots_cat(tmp_path):
    shots = tmp_path / "shots"
    shots.mkdir()
    t = _table()
    cat = replace(t.categories["checkin.failed"], evidence_paths=(str(shots),))
    return t, cat, shots


def test_evidence_files_snapshotted_with_hash_into_notify_ctx(tmp_path):
    # Fails if no snapshot is taken (registering the original path - overwritten next run) / no hash / snapshot differs from the pushed image
    import hashlib
    t, cat, shots = _shots_cat(tmp_path)
    (shots / "wandou_fail_open.png").write_bytes(b"\x89PNG-this-run")
    sdir = tmp_path / "st"
    res = NF.deliver(cat, t, title="豌豆打卡失败", body="正文", rid="r1", reg=_reg(), sdir=sdir,
                     fs_for=lambda bot: FakeFs(bot.id), evidence_files=[str(shots / "wandou_fail_open.png")])
    rec = json.loads((sdir / "notify_ctx.json").read_text())[res.deliveries[0]["message_id"]]
    snaps = [p for p in rec["evidence_paths"] if "evshots" in p]
    assert len(snaps) == 1 and str(shots) in rec["evidence_paths"]
    want = hashlib.sha256(b"\x89PNG-this-run").hexdigest()
    assert rec["evidence_sha"] == {snaps[0]: want}
    (shots / "wandou_fail_open.png").write_bytes(b"\x89PNG-next-run")          # the next run overwrites the original
    from pathlib import Path
    assert Path(snaps[0]).read_bytes() == b"\x89PNG-this-run"                    # snapshot unchanged


def test_evidence_files_outside_category_dirs_or_not_images_are_skipped(tmp_path):
    # Fails if arbitrary files (outside evidence dirs / non-images / symlinks) are copied into the system bot's readable scope, or a copy failure blocks the notification
    t, cat, shots = _shots_cat(tmp_path)
    other = tmp_path / "secret"
    other.mkdir()
    (other / "x.png").write_bytes(b"\x89PNG")
    (shots / "token.txt").write_text("abc")
    (shots / "link.png").symlink_to(other / "x.png")
    sdir = tmp_path / "st"
    sdir.mkdir()
    res = NF.deliver(cat, t, title="t", body="b", rid="r1", reg=_reg(), sdir=sdir, fs_for=lambda bot: FakeFs(bot.id),
                     evidence_files=[str(other / "x.png"), str(shots / "token.txt"), str(shots / "link.png"),
                                     str(shots / "missing.png")])
    rec = json.loads((sdir / "notify_ctx.json").read_text())[res.deliveries[0]["message_id"]]
    assert "evidence_sha" not in rec and rec["evidence_paths"] == [str(shots)]
    assert not (sdir / "evshots").exists() or not any((sdir / "evshots").iterdir())


def test_owner_push_passes_evidence_files_and_rejects_garbage(monkeypatch):
    # Fails if evidence_files is not passed to deliver, or bad JSON silently drops evidence
    calls, _ = _patch_deliver(monkeypatch), _bark(monkeypatch)
    notify.owner_push({"title": "t", "body": "b", "category": "klasso", "evidence_files": '["/a/x.png"]'}, _Ctx())
    assert calls[0][1]["evidence_files"] == ["/a/x.png"]
    for bad in ("nope", '{"a": 1}', "[1]"):
        with pytest.raises(BeforeEffectError):
            notify.owner_push({"title": "t", "body": "b", "category": "klasso", "evidence_files": bad}, _Ctx())
