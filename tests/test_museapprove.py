# -*- coding: utf-8 -*-
"""muse.approve: Gideon verifies Muse's approval sheet, taps "Allow" / "Deny" itself and reads back.
The fake phone renders XML from a real screen read of a listing-publish approval sheet (header "创建 Marketplace 交易帖" -> title / price / initial status /
condition / category / location / delivery / description -> Allow / Deny (text nodes not tappable, parents are) -> 消息 / Muse / 需要批准);
never touches the phone or the DB. Field labels and reasons are Chinese by design (they match the Chinese app UI / owner-facing reasons)."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import museapprove as A
from gideon.connectors import musechat as M
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store

NOW = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
TITLE = "White Clip-On Lamp Holder with Inline Switch"
DESC = ("White plug-in lamp holder with an adjustable head and an on/off switch on the cord. Clips onto a desk or shelf "
        "for space-saving task lighting. Pickup near Example Mall, Example City.")
ALLOW_BOX, DENY_BOX = "[60,1700][520,1820]", "[560,1700][1020,1820]"
ALLOW_XY, DENY_XY = (290, 1760), (790, 1760)


def _node(rid="", text="", cls="android.view.View", bounds="[0,0][1080,100]", clickable="false", desc="", kids=""):
    return (f'<node text="{escape(text)}" resource-id="{rid}" class="{cls}" content-desc="{escape(desc)}" '
            f'clickable="{clickable}" bounds="{bounds}">{kids}</node>')


def _t(text, y=0):
    return _node(text=text, cls="android.widget.TextView", bounds=f"[60,{y}][1020,{y + 40}]")


def lamp_fields(title=TITLE, price="15 CAD", desc=DESC):
    return [("标题", title), ("价格", price), ("初始状态", "已发布"), ("商品状况", "used good"), ("类别", "home"),
            ("位置", "Example City, British Columbia"), ("投放方式", "public meetup"), ("描述", desc)]


def sheet(header="创建 Marketplace 交易帖", fields=None, allow="允许", deny="拒绝", extra_allow=False, images=0):
    fields = lamp_fields() if fields is None else fields
    rows = _t(header, 400) + "".join(_t(k, 460 + 80 * i) + _t(v, 500 + 80 * i) for i, (k, v) in enumerate(fields))
    rows += "".join(_node(desc="图片", bounds="[60,1500][200,1600]") for _ in range(images))
    btns = _node(clickable="true", bounds=ALLOW_BOX, kids=_t(allow, 1740))     # text not tappable, parent tappable (as on the device)
    if deny:
        btns += _node(clickable="true", bounds=DENY_BOX, kids=_t(deny, 1740))
    if extra_allow:
        btns += _node(clickable="true", bounds="[60,1850][520,1950]", kids=_t("允许", 1880))
    return _node(bounds="[0,350][1080,2000]", kids=rows + _node(bounds="[0,1700][1080,1820]", kids=btns)) \
        + _t("消息", 1900) + _t("Muse", 1940) + _t("需要批准", 1980)


STREAM = _node("hatch-streaming-cursor", desc="Muse,努力工作中")


def chat(muse_msgs=("Publishing now.",), body=""):
    msgs = _node("hatch-message-user", kids=_t("Hi Muse, please publish ref idle-941539d0", 200))
    msgs += "".join(_node("hatch-message-assistant", kids=_t(t, 260)) for t in muse_msgs)
    inp = _node("hatch-message-input", "", "android.widget.EditText", "[180,2100][762,2200]", "true")
    return "<?xml version='1.0'?><hierarchy>" + _node("hatch-chat-view", kids=msgs + inp + body) + "</hierarchy>"


class FakePhone(M.Phone):
    """screens: screens returned by each dump before tapping (the last one sticks); after: screens returned by each dump after tapping a coordinate."""

    def __init__(self, before, after=None):
        self.before, self.after, self.taps, self.events = list(before), list(after or []), [], []

    def wake(self):
        self.events.append("wake")

    def open(self):
        self.events.append("open")

    def done(self):
        self.events.append("done")

    def tap(self, x, y):
        self.taps.append((x, y))

    def dump(self):
        q = self.after if self.taps else self.before
        return q.pop(0) if len(q) > 1 else q[0]


class NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Ctx:
    def __init__(self, phone, *, actor="alex", busy=""):
        self.actor, self.request_id, self.run = actor, "rq-ap-1", None
        self.now = lambda: NOW
        self.muse_phone, self.muse_busy = phone, lambda now: busy
        self.muse_lock, self.muse_sleep = NoLock(), lambda s: None
        self.muse_push = lambda *a, **k: "succeeded"


LAMP = {"kind": "publish", "title": TITLE, "price": "15", "description": DESC, "photos": 1, "ref": "idle-941539d0",
        "category": "Home Goods", "condition": "Used - Good"}      # a real final draft; the sheet shows home / used good
AFTER_ALLOW = [chat(muse_msgs=("Publishing now.",)), chat(muse_msgs=("Publishing now.",), body=STREAM)]


# ---------- parsing (shape of real samples) ----------

def test_lamp_sheet_is_read_field_by_field():
    # Fails if: lookup uses the tappable attribute of the "Allow" text node itself (not tappable -> sheet not found); field names / values misaligned; "消息 / Muse" after the buttons taken as content
    card, why = A.find_card(chat(body=sheet()))
    assert not why and card.allow_xy == ALLOW_XY and card.deny_xy == DENY_XY
    assert card.fields["title"] == TITLE and card.fields["price"] == "15 CAD" and card.fields["description"] == DESC
    assert card.actions == ["create"] and card.photos_shown is None
    assert "消息" not in card.loose and "需要批准" not in card.loose


def test_musechat_parse_sees_sheet_approval_but_not_bubble_word():
    # Fails if: the sheet's non-tappable "Allow / Deny" give approvals=[], so peek / reply waiting can't see Muse waiting for approval;
    # or conversely a "Deny" paragraph in Muse's reply is taken as an approval
    assert M.parse(chat(body=sheet())).approvals == ["允许", "拒绝"]
    bubble = chat(body=_node("hatch-message-assistant", clickable="true", bounds="[0,300][1080,400]",
                             kids=_t("拒绝", 320)))                 # the bubble itself is tappable (long-press menu)
    assert M.parse(bubble).approvals == [] and A.find_card(bubble) == (None, "")
    chip = _node("hatch-message-assistant", kids=_node(clickable="true", bounds="[96,300][500,360]", kids=_t("允许", 320)))
    card, why = A.find_card(chat(body=chip + sheet()))       # an "Allow" option inside a bubble doesn't count as a second approval button
    assert not why and card.allow_xy == ALLOW_XY


def test_judge_matching_publish_card_allows():
    # Fails if: not tapped even though every field matches (the owner would still have to tap on the phone)
    card, _ = A.find_card(chat(body=sheet()))
    assert A.judge(card, A._expect(LAMP)) == ("allow", [])


@pytest.mark.parametrize("fields,word", [
    (lamp_fields(price="16 CAD"), "价格"),
    (lamp_fields(price="15 USD"), "价格"),
    (lamp_fields(title="White Lamp Holder"), "标题"),
    (lamp_fields(desc="Brand new lamp."), "描述"),
])
def test_judge_any_difference_denies(fields, word):
    # Fails if: allowed although price / currency / title / description differ from the final draft (what gets listed isn't what the owner approved)
    card, _ = A.find_card(chat(body=sheet(fields=fields)))
    d, bad = A.judge(card, A._expect(LAMP))
    assert d == "deny" and any(b.startswith(word) for b in bad)


def test_judge_photo_count_compared_when_shown():
    # Fails if: the photo count shown on the sheet isn't compared (fewer photos still published)
    card, _ = A.find_card(chat(body=sheet(images=2)))
    assert card.photos_shown == 2 and A.judge(card, A._expect(LAMP))[0] == "deny"
    card, _ = A.find_card(chat(body=sheet(images=1)))
    assert A.judge(card, A._expect(LAMP)) == ("allow", [])


@pytest.mark.parametrize("header,fields,kind", [
    ("续期 Marketplace 交易帖", None, "publish"),               # not what Gideon asked for
    ("创建 Marketplace 交易帖", [("类别", "home")], "publish"),    # title / price unreadable
    ("Muse 想用工具", None, "publish"),                         # unrecognized action
    ("创建 Marketplace 交易帖", None, "read"),                    # read-only query but a write action pops up
])
def test_judge_unrecognized_is_skipped_not_denied(header, fields, kind):
    # Fails if: unrecognized / unrelated sheets are tapped (could be another flow's sheet awaiting the owner)
    card, _ = A.find_card(chat(body=sheet(header=header, fields=fields)))
    exp = A._expect(LAMP) if kind == "publish" else {"kind": kind}
    assert A.judge(card, exp)[0] == "skip"


def test_judge_renew_and_read():
    # Fails if: a renew sheet with matching title isn't tapped / a different title is tapped; read-only view sheets not tapped
    card, _ = A.find_card(chat(body=sheet(header="续期 Marketplace 交易帖", fields=[("标题", TITLE)])))
    assert A.judge(card, {"kind": "renew", "title": TITLE}) == ("allow", [])
    assert A.judge(card, {"kind": "renew", "title": "Other thing"})[0] == "deny"
    card, _ = A.find_card(chat(body=sheet(header="Muse 想看看", fields=[("操作", "查看 Marketplace 交易帖"), ("标题", TITLE)])))
    assert A.judge(card, {"kind": "read"}) == ("allow", [])


def test_always_allow_and_ambiguous_buttons_are_never_tapped():
    # Fails if: "Always allow" is tapped when it's the only option (permanent permission); with two "Allow" on screen one is tapped at random
    card, why = A.find_card(chat(body=sheet(allow="始终允许")))
    assert card is None and not why
    card, why = A.find_card(chat(body=sheet(extra_allow=True)))
    assert card is None and "2 个" in why


# ---------- capability: tap + read back ----------

def test_allow_taps_parent_and_reads_back_card_gone():
    # Fails if: no tap / tap outside the text node's coordinates / sheet disappearance not read back / screen not turned off
    ph = FakePhone([chat(body=sheet())], list(AFTER_ALLOW))
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["decision"] == "allow" and r["gone"] and r["continued"] and ph.taps == [ALLOW_XY]
    assert ph.events[-1] == "done" and A.verify(LAMP, r, None)[0]


def test_mismatch_taps_deny_and_reports_why():
    # Fails if: allow tapped despite a mismatch / deny tapped without saying what's wrong
    ph = FakePhone([chat(body=sheet(fields=lamp_fields(price="150 CAD")))], [chat()])
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["decision"] == "deny" and ph.taps == [DENY_XY] and "价格" in r["reasons"][0]
    assert A.verify(LAMP, r, None)[0]


def test_unrecognized_card_is_not_tapped():
    # Fails if: an unrecognized sheet is tapped
    ph = FakePhone([chat(body=sheet(header="Muse 想用工具"))])
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["decision"] == "skip" and not ph.taps and A.verify(LAMP, r, None)[0]


def test_no_card_on_screen_is_none_without_tap():
    # Fails if: taps happen with no sheet present
    ph = FakePhone([chat()])
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["decision"] == "none" and not ph.taps


def test_card_changing_between_reads_waits_until_stable():
    # Fails if: tapping by the first screen while the sheet animates / was just replaced (tapping what shouldn't be tapped when two screens differ)
    ph = FakePhone([chat(body=sheet(fields=lamp_fields(price="16 CAD"))), chat(body=sheet()), chat(body=sheet())],
                   list(AFTER_ALLOW))
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["decision"] == "allow" and ph.taps == [ALLOW_XY]


def test_card_still_there_after_tap_is_unknown():
    # Fails if: success reported though the sheet didn't disappear / BeforeEffectError raised (executor records failed and the caller taps again)
    ph = FakePhone([chat(body=sheet())], [chat(body=sheet())])
    with pytest.raises(RemoteOutcomeUnknown):
        A.approve(dict(LAMP), Ctx(ph))
    assert ph.taps == [ALLOW_XY] and ph.events[-1] == "done"


def test_allow_without_muse_continuing_fails_verify():
    # Fails if: success counted although Muse didn't continue after allow (sheet gone but no new content)
    r = {"decision": "allow", "gone": True, "continued": False}
    assert not A.verify(LAMP, r, None)[0]
    assert A.verify(LAMP, {**r, "decision": "deny"}, None)[0]


def test_dump_error_before_tap_is_before_effect():
    # Fails if: an adb error before tapping is recorded as unknown by the executor (a write capability's plain exception) -> caller doesn't dare tap again
    class Broken(FakePhone):
        def dump(self):
            raise RuntimeError("adb: device offline")
    ph = Broken([""])
    with pytest.raises(BeforeEffectError):
        A.approve(dict(LAMP), Ctx(ph))
    assert not ph.taps


@pytest.mark.parametrize("params,ctx_kw", [
    ({**LAMP}, {"actor": "sam"}),
    ({"kind": "publish", "price": "15"}, {}),                # publishing requires a title
    ({"kind": "delete"}, {}),
    ({**LAMP}, {"busy": "豌豆打卡 08:30"}),
])
def test_rejected_before_touching_phone(params, ctx_kw):
    # Fails if: non-owner / missing expectations / unknown kind / waking the phone during check-in windows
    ph = FakePhone([chat(body=sheet())])
    with pytest.raises(BeforeEffectError):
        A.approve(params, Ctx(ph, **ctx_kw))
    assert not ph.events and not ph.taps


def test_registered_write_capability_with_verify():
    # Fails if: not registered as a write capability / no verify / wrong expert or machine
    cap = next(c for c in C.registry().capabilities if c.id == "muse.approve")
    assert cap.kind == "write" and cap.verify and cap.expert == "gideon-muse" and list(cap.runs_on) == ["server"]


def test_executor_replay_does_not_tap_again(tmp_path, monkeypatch):
    # Fails if: the same request_id taps again (executor receipt didn't block it)
    ph = FakePhone([chat(body=sheet())], list(AFTER_ALLOW))
    monkeypatch.setattr(M, "AdbPhone", lambda ctx: ph)
    monkeypatch.setattr(M, "checkin_busy", lambda now: "")
    monkeypatch.setattr(M, "DeviceLock", NoLock)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    ex = Executor(C.registry(), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", allow_disabled=True,
                  allow_any_host=True, now=lambda: NOW)
    params = {k: v for k, v in LAMP.items()}
    a = ex.execute("muse.approve", params, principal_kind="cli", principal_id="alex", request_id="rq-ap-9")
    assert a.status == "succeeded" and a.receipt.result["decision"] == "allow", a.as_dict()
    b = ex.execute("muse.approve", params, principal_kind="cli", principal_id="alex", request_id="rq-ap-9")
    assert b.receipt.replayed and ph.taps == [ALLOW_XY]


def test_real_edit_sheet_from_1207_fixture():
    # Fails if (real device dump of the sheet shown when Muse was asked to change a price): the "Allow" parent isn't recognized / wrong coordinates (real tap at 540,1219);
    # "action" (操作) not treated as a field, action judged from Muse's plain-language summary; edit treated as publish and allowed
    xml = (Path(__file__).parent / "fixtures" / "muse_approval_edit_1207.xml").read_text()
    card, why = A.find_card(xml)
    assert not why and card.allow_xy == (540, 1219) and card.deny_xy == (540, 1377)
    assert card.fields["action"] == "编辑 Marketplace 交易帖" and card.fields["title"] == TITLE
    assert card.fields["new_price"] == "15" and card.actions == ["edit"]
    assert M.parse(xml).approvals == ["允许", "拒绝"]
    assert A.judge(card, A._expect(LAMP))[0] == "skip"
    assert A.judge(card, {"kind": "renew", "title": TITLE})[0] == "skip"


def test_action_field_wins_over_summary_sentence():
    # Fails if: words like "update / mark" in Muse's summary make a publish sheet with "action: create" count as another action (never tappable)
    fields = [("操作", "创建 Marketplace 交易帖")] + lamp_fields()
    card, _ = A.find_card(chat(body=sheet(header="你的助手 想要创建并更新、标记一个交易帖", fields=fields)))
    assert card.actions == ["create"] and A.judge(card, A._expect(LAMP)) == ("allow", [])



# ---------- review regressions (round 1) ----------

@pytest.mark.parametrize("action,kind", [
    ("Relist Marketplace listing", "renew"),                   # renewal instructions forbid relisting
    ("查看交易帖并接受报价", "read"),                             # a write action chained into a read-only one
    ("创建 Marketplace 交易帖并发送消息", "publish"),
    ("查看交易帖然后归档", "read"),                                # only the conjunction reveals the second action
    ("创建 Marketplace 交易帖并置顶", "publish"),
])
def test_relist_and_compound_actions_are_not_auto_clicked(action, kind):
    # Fails if: relist passes as renew; "view … and accept offer" matches only read and passes as read-only
    card, _ = A.find_card(chat(body=sheet(header="x", fields=[("操作", action)] + lamp_fields())))
    exp = {"kind": kind, "title": TITLE} if kind != "publish" else A._expect(LAMP)
    assert A.judge(card, exp)[0] == "skip"


def test_read_needs_action_field_that_is_only_viewing():
    # Fails if: read-only sheets pass on loose keywords (unreliable without an "action" field)
    card, _ = A.find_card(chat(body=sheet(header="查看 Marketplace 交易帖", fields=[("标题", TITLE)])))
    assert A.judge(card, {"kind": "read"})[0] == "skip"


def test_shared_control_for_allow_and_deny_is_not_tapped():
    # Fails if: "Allow" and "Deny" share one tappable control and it is tapped although which one fires is unclear
    rows = _t("创建 Marketplace 交易帖", 400) + "".join(_t(k, 460) + _t(v, 500) for k, v in lamp_fields())
    btn = _node(clickable="true", bounds="[60,1700][1020,1820]", kids=_t("允许", 1740) + _t("拒绝", 1740))
    card, why = A.find_card(chat(body=_node(bounds="[0,350][1080,2000]", kids=rows + btn) + _t("需要批准", 1980)))
    assert card is None and "同一个可点控件" in why


@pytest.mark.parametrize("shown,want", [("15 CAD", 15.0), ("CA$15", 15.0), ("$1,200.00", 1200.0), ("15", 15.0),
                                        ("15 AUD", None), ("-15 CAD", None), ("−15 CAD", None), ("15–25 CAD", None),
                                        ("15 USD", None), ("about 15 CAD", None)])
def test_price_is_whole_string_cad_only(shown, want):
    # Fails if: the first number is taken, passing other currencies / negatives / ranges (15 AUD, -15, 15–25 all as 15 CAD)
    assert A.price_of(shown) == want


def test_category_and_condition_are_compared():
    # Fails if: a wrong category / condition on the sheet passes; or a Marketplace category name (home) differing from the draft (Home Goods) is wrongly denied
    card, _ = A.find_card(chat(body=sheet()))
    assert A.judge(card, A._expect(LAMP)) == ("allow", [])
    for k, v in (("类别", "electronics"), ("商品状况", "new")):
        fields = [(a, v if a == k else b) for a, b in lamp_fields()]
        card, _ = A.find_card(chat(body=sheet(fields=fields)))
        d, bad = A.judge(card, A._expect(LAMP))
        assert d == "deny" and bad[0].startswith("类别" if k == "类别" else "成色")


def test_truncated_description_is_skipped():
    # Fails if: a description ending in an ellipsis is compared by prefix only, so a really shortened description passes
    card, _ = A.find_card(chat(body=sheet(fields=lamp_fields(desc="White plug-in lamp holder…"))))
    assert A.judge(card, A._expect(LAMP))[0] == "skip"


def test_card_for_another_item_ref_is_skipped():
    # Fails if: a sheet naming another item id (same-name same-price old item / another item) passes
    card, _ = A.find_card(chat(body=sheet(header="你的助手 想要创建交易帖(编号 idle-aaaa1111)", fields=lamp_fields())))
    assert A.judge(card, A._expect(LAMP))[0] == "skip"


def test_renew_needs_title_and_matching_link():
    # Fails if: a renew sheet without a title passes; a sheet showing another listing's link passes
    card, _ = A.find_card(chat(body=sheet(header="x", fields=[("操作", "续期 Marketplace 交易帖"), ("链接", "https://f.b/1")])))
    assert A.judge(card, {"kind": "renew", "title": TITLE})[0] == "skip"
    card, _ = A.find_card(chat(body=sheet(header="x", fields=[("操作", "续期 Marketplace 交易帖"), ("交易帖或商品", TITLE),
                                                             ("链接", "https://f.b/2")])))
    assert A.judge(card, {"kind": "renew", "title": TITLE, "link": "https://f.b/1"})[0] == "deny"
    assert A.judge(card, {"kind": "renew", "title": TITLE, "link": "https://f.b/2/"}) == ("allow", [])


def test_card_only_moved_after_tap_is_not_gone():
    # Fails if: the same sheet merely moved after tapping (signature includes coordinates) counts as gone -> false "denied" / "allowed"
    moved = chat(body=sheet().replace(ALLOW_BOX, "[60,1600][520,1700]").replace(DENY_BOX, "[560,1600][1020,1700]"))
    ph = FakePhone([chat(body=sheet())], [moved])
    with pytest.raises(RemoteOutcomeUnknown):
        A.approve(dict(LAMP), Ctx(ph))


def test_old_chat_reappearing_is_not_muse_continuing_but_later_stream_is():
    # Fails if: old chat revealed when the sheet closes counts as Muse continuing; or a normal allow where generation starts a bit later counts as not continuing
    ph = FakePhone([chat(body=sheet())], [chat(muse_msgs=("Old reply.",))] * 3 + [chat(muse_msgs=("Old reply.",), body=STREAM)])
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["gone"] and r["continued"]
    ph = FakePhone([chat(body=sheet())], [chat(muse_msgs=("Old reply.",))])
    r = A.approve(dict(LAMP), Ctx(ph))
    assert r["gone"] and not r["continued"] and not A.verify(LAMP, r, None)[0]



# ---------- review regressions (round 2) ----------

def test_allow_without_muse_marker_or_container_is_not_a_card():
    # Fails if: an ordinary "Allow" on a page (no Muse "需要批准" marker / not in the Meta AI app / buttons and content in different containers) is taken as an approval sheet,
    # assembling title and price from the whole screen
    no_marker = chat(body=sheet()).replace(_t("需要批准", 1980), "")
    assert A.find_card(no_marker)[0] is None and "需要批准" in A.find_card(no_marker)[1]
    other_app = chat(body=sheet()).replace('<node text="允许"', '<node package="com.android.settings" text="允许"')
    assert A.find_card(other_app)[0] is None
    loose_btn = chat(body=_t("创建 Marketplace 交易帖", 400) + _t("标题", 460) + _t(TITLE, 500)
                 + _node(clickable="true", bounds=ALLOW_BOX, kids=_t("允许", 1740)) + _t("需要批准", 1980))
    assert A.find_card(loose_btn)[0] is None


@pytest.mark.parametrize("action,want", [("查看 Marketplace 交易帖", "allow"), ("查看交易帖的到期时间", "allow"),
                                         ("View listings", "allow"), ("查看交易帖后归档", "skip"),
                                         ("查看交易帖再改价", "skip"), ("搜索买家", "skip")])
def test_read_only_is_a_whitelist(action, want):
    # Fails if: the read-only check accepts any text after "view" ("view listing then archive" auto-allowed)
    card, _ = A.find_card(chat(body=sheet(header="x", fields=[("操作", action), ("标题", TITLE)])))
    assert A.judge(card, {"kind": "read"})[0] == want


def test_renew_requires_expected_title():
    # Fails if: renew can be verified without an expected title (could renew another listing just because the price matches)
    ph = FakePhone([chat(body=sheet())])
    with pytest.raises(BeforeEffectError):
        A.approve({"kind": "renew", "price": "15"}, Ctx(ph))
    assert not ph.events


def test_mismatch_skip_mode_does_not_deny():
    # Fails if: deny is tapped although the caller can't tell whether the sheet is its own (sheet covers the chat) -> may deny another flow's sheet
    card, _ = A.find_card(chat(body=sheet(fields=lamp_fields(price="16 CAD"))))
    d, why = A.judge(card, {**A._expect(LAMP), "mismatch": "skip"})
    assert d == "skip" and any("价格" in w for w in why)


def test_scrolled_card_after_deny_is_not_gone():
    # Fails if: the same sheet scrolled to show one field fewer (content changed, buttons still there) counts as gone -> false "denied"
    scrolled = chat(body=sheet(fields=lamp_fields()[1:]))
    ph = FakePhone([chat(body=sheet(fields=lamp_fields(price="16 CAD")))], [scrolled])
    with pytest.raises(RemoteOutcomeUnknown):
        A.approve(dict(LAMP), Ctx(ph))


def test_old_messages_scrolling_is_not_continuing_but_new_muse_reply_is():
    # Fails if: old messages scrolling out / in (list changed) count as Muse continuing; or Muse's new sentence doesn't count
    scrolled = [chat(muse_msgs=("A", "B")), chat(muse_msgs=("A", "B")), chat(muse_msgs=("B",))]
    ph = FakePhone([chat(body=sheet())], scrolled)
    assert not A.approve(dict(LAMP), Ctx(ph))["continued"]
    fresh = [chat(muse_msgs=("A",)), chat(muse_msgs=("A",)), chat(muse_msgs=("A", "Listing submitted."))]
    ph = FakePhone([chat(body=sheet())], fresh)
    assert A.approve(dict(LAMP), Ctx(ph))["continued"]


# ---------- kind=price: a price change Alex already agreed to ----------

EDIT_XML = Path(__file__).parent / "fixtures" / "muse_approval_edit_1207.xml"
LINK = "https://www.facebook.com/marketplace/item/1000000000000001/"
PRICE = {"kind": "price", "title": TITLE, "price": "15", "ref": "idle-941539d0", "link": LINK}


def edit_fields(new_price="15", title=TITLE, extra=()):
    return [("操作", "编辑 Marketplace 交易帖"), ("交易帖或商品", title), ("链接", LINK.rstrip("/")),
            ("当前状态", "Available"), ("新价格", new_price), *extra]


def test_price_kind_on_real_edit_sheet_allows_only_same_item_and_amount():
    # Red if: judge does not accept kind=price (a price-change sheet is always skipped → the relay counts as failed); or a wrong new price / title / link / ref is also allowed
    card, _ = A.find_card(EDIT_XML.read_text())
    assert A.judge(card, A._expect(PRICE)) == ("allow", [])
    d, why = A.judge(card, A._expect({**PRICE, "price": "9"}))
    assert d == "deny" and any("新价格" in w for w in why)
    d, why = A.judge(card, A._expect({**PRICE, "price": "9", "mismatch": "skip"}))
    assert d == "skip" and any("新价格" in w for w in why)
    assert A.judge(card, A._expect({**PRICE, "title": "Desk Lamp", "link": None}))[0] == "skip"   # without a link only the title identifies it; unsure = no tap
    # Seen on a real phone: the title was changed after listing (Desk Lamp) and the sheet link = this listing → identified by link, a different title does not matter
    assert A.judge(card, A._expect({**PRICE, "title": "White Clip-On Desk Lamp Holder with Inline Switch"})) == ("allow", [])
    assert A.judge(card, A._expect({**PRICE, "title": None})) == ("allow", [])
    assert A.judge(card, A._expect({**PRICE, "link": "https://www.facebook.com/marketplace/item/1/"}))[0] == "deny"
    assert A.judge(card, A._expect({**PRICE, "ref": "idle-0000aaaa"}))[0] == "skip"
    assert A.judge(card, A._expect({**LAMP}))[0] == "skip"           # a publish expectation ⛔ must not tap an edit sheet


@pytest.mark.parametrize("fields,word", [
    (edit_fields(extra=(("描述", DESC),)), "别的字段"),              # the price change also changes the description
    (edit_fields(extra=(("价格", "15"),)), "别的字段"),              # cannot tell which is the new price
    ([f for f in edit_fields() if f[0] != "新价格"], "新价格"),
    ([f for f in edit_fields() if f[0] != "交易帖或商品"], "标题"),
    (edit_fields(extra=(("新标题", "Black Desk Lamp"),)), "认不出"),      # a field name not in FIELDS ends up as loose text
    ([f for f in edit_fields() if f[0] != "操作"], "操作"),          # no "action" field: only Muse's plain summary would be left to judge the action
])
def test_price_kind_skips_sheet_that_is_not_only_a_price(fields, word):
    # Red if: "Allow" is tapped although the edit sheet has extra fields / lacks the new price or title
    card, _ = A.find_card(chat(body=sheet(header="你的助手 想要改价", fields=fields)))
    d, why = A.judge(card, A._expect(PRICE))
    assert d == "skip" and any(word in w for w in why), why


def test_price_kind_needs_title_and_price():
    # Red if: verification runs without a title / amount (matching one side only could change another listing's price)
    for p in ({"kind": "price", "price": "9"}, {"kind": "price", "title": TITLE}, {"kind": "price", "link": LINK}):
        with pytest.raises(BeforeEffectError):
            A._expect(p)
    assert A._expect({"kind": "price", "link": LINK, "price": "9"})["price"] == 9.0      # a link alone identifies the listing


def test_price_allow_taps_real_parent_and_reads_back():
    # Red if: on the real dump the "Allow" parent node (540,1219) is not tapped / no read-back after the tap; kind=price uses the same tap code
    ph = FakePhone([EDIT_XML.read_text()], list(AFTER_ALLOW))
    out = A.approve(dict(PRICE), Ctx(ph))
    assert out["decision"] == "allow" and ph.taps == [(540, 1219)] and out["gone"] and out["continued"]
    assert A.verify(PRICE, out, None)[0]
    ph = FakePhone([EDIT_XML.read_text()])
    out = A.approve({**PRICE, "price": "9", "mismatch": "skip"}, Ctx(ph))
    assert out["decision"] == "skip" and not ph.taps


def test_price_kind_never_allows_without_confirming_which_listing():
    # Red if: the expectation gives only a link and the sheet has none (or only a title, the sheet's differs and has no link) → another listing is allowed by amount with no identity checked
    no_link = [f for f in edit_fields() if f[0] != "链接"]
    card, _ = A.find_card(chat(body=sheet(header="你的助手 想要改价", fields=no_link)))
    d, why = A.judge(card, A._expect({"kind": "price", "link": LINK, "price": "15"}))
    assert d == "skip" and any("认不准是哪条" in w for w in why)
    assert A.judge(card, A._expect({"kind": "price", "title": "Desk Lamp", "price": "15"}))[0] == "skip"
    assert A.judge(card, A._expect({"kind": "price", "title": TITLE, "price": "15"})) == ("allow", [])   # without a link, identified by title
