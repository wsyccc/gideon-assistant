# -*- coding: utf-8 -*-
"""Self-healing when a Meta AI popup blocks the Muse chat page: code tier -> Qwen -> Codex -> agy -> Claude;
healed only when code reads back the chat page; on total failure the owner is notified with the title verbatim + screenshot. Never touches the phone, real models or Feishu.
Popup labels, notes and notification fragments are Chinese by design (Chinese app UI / owner-facing text)."""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from gideon.agents.base import AgentResult, Attempt
from gideon.connectors import musechat as M
from gideon.connectors import musepopup as MP
from tests.test_musechat import Ctx, FakePhone, _node

FIX = Path(__file__).parent / "fixtures"
POPUP_1207 = (FIX / "muse_voice_popup_1207.xml").read_text(encoding="utf-8")
TALK_XY, LATER_XY = (540, 1632), (540, 1790)      # centers of the outer tappable Views of "与Muse对话" / "以后再说"
def GUARD(x):
    """The same criterion _ready passes to heal."""
    return M._popup_like(M.parse(x))


def _popup(title, buttons, *, pkg="com.facebook.aura", extra=""):
    """A popup covering the chat page (full window, no hatch-message-input); buttons = [(text, bounds)], text on non-tappable children."""
    def n(text="", clickable="false", bounds="[0,0][1080,100]", kids=""):
        return (f'<node text="{text}" resource-id="" class="android.view.View" package="{pkg}" content-desc="" '
                f'clickable="{clickable}" bounds="{bounds}">{kids}</node>')
    body = n(title, bounds="[102,1010][978,1090]") + extra + "".join(
        n(clickable="true", bounds=b, kids=n(t, bounds=b)) for t, b in buttons)
    return f"<?xml version='1.0'?><hierarchy>{n(bounds='[0,0][1080,1920]', kids=body)}</hierarchy>"


class PopupPhone(FakePhone):
    """With the popup open, dumps show the popup; tapping inside close_xy closes it and returns to the chat page; tapping elsewhere does nothing (sticky = never closes)."""

    def __init__(self, popup, close_xy=(), **kw):
        super().__init__(**kw)
        self.popup, self.close_xy, self.taps, self.shots = popup, set(close_xy), [], 0

    def tap(self, x, y):
        self.taps.append((x, y))
        if self.popup is not None:
            if (x, y) in self.close_xy:
                self.popup = None
            return
        super().tap(x, y)

    def dump(self):
        return self.popup if self.popup is not None else super().dump()

    def screenshot(self, path):
        self.shots += 1
        path.write_bytes(b"\x89PNG fake")
        return True


class PCtx(Ctx):
    """Records pushed images; model tiers inject a fake run_agent (results per tier)."""

    def __init__(self, phone, answers=None, *, tmp=None):
        super().__init__(phone)
        self.images, self.calls = [], []
        self.answers = answers or {}
        self.muse_snap_dir = tmp
        self.muse_push = self._push
        self.muse_agent = self._agent

    def _push(self, title, body, cat, request_id=None, images=()):
        self.pushed.append((title, body, cat))
        self.images.append(list(images))
        return "succeeded"

    def _agent(self, task, chain=()):
        assert len(chain) == 1                       # one tier per call: escalate only if the read-back shows it isn't healed
        self.calls.append((chain[0], task))
        a = self.answers.get(chain[0])
        if a is None:
            return AgentResult(ok=False, attempts=[Attempt(chain[0], "unavailable", "not deployed")])
        return AgentResult(ok=True, backend=chain[0], text=str(a), data=a, attempts=[Attempt(chain[0], "ok")])


# ---------------- replay of the real popup ----------------

def test_1207_popup_parsed_title_and_only_later_is_safe():
    # Fails if: button text on non-tappable children isn't recognized / "与Muse对话" is on the safe list / title taken from button text
    p = MP.parse(POPUP_1207)
    assert p.title == "你的Muse现在可以讲话了"
    assert [b.label for b in p.buttons] == ["与Muse对话", "以后再说"]
    assert [(b.label, b.xy) for b in p.safe] == [("以后再说", LATER_XY)]
    assert MP.known_dismiss(p).xy == LATER_XY


def test_real_chat_page_with_approval_is_left_alone():
    # Fails if: a real approval-sheet dump (chat page + Allow / Deny) is taken as a popup / Allow, Deny, top-bar "Muse", voice input end up on the safe list
    xml = (FIX / "muse_approval_edit_1207.xml").read_text(encoding="utf-8")
    s = M.parse(xml)
    assert s.chat and s.input_xy and not M._popup_like(s)
    labels = [b.label for b in MP.parse(xml).safe]
    assert not {"允许", "拒绝", "Muse", "语音输入", "添加附件", "打开Muse的主页"} & set(labels)


def test_1207_replay_program_taps_later_and_message_goes_out(tmp_path):
    # Fails if: _ready doesn't recognize the popup and only reports "won't open" / taps "与Muse对话" / calls a model although the code tier knows the button
    ph = PopupPhone(POPUP_1207, close_xy=[LATER_XY], frames=[("reply", ["pong"])])
    ctx = PCtx(ph, tmp=tmp_path)
    r = M.chat({"text": "Hi Muse, reply pong"}, ctx)
    assert ph.sent == ["Hi Muse, reply pong"] and r["reply"] == "pong"
    assert LATER_XY in ph.taps and TALK_XY not in ph.taps
    assert r["popup_dismissed"] == "程序:以后再说"
    assert ctx.calls == [] and ctx.pushed == []


def test_popup_in_window_over_chat_without_input_is_dismissed():
    # Fails if: an overlay drawn inside the chat page (hatch-chat-view present, input box absent) isn't treated as a popup -> "won't open"
    sheet = (_node("hatch-chat-view", kids=_node("hatch-message-assistant", kids=_node(text="old reply")) +
             _node(text="Meet voice mode") + _node(clickable="true", bounds="[0,1500][1080,1600]",
                                                   kids=_node(text="Not now"))))
    ph = PopupPhone(f"<?xml version='1.0'?><hierarchy>{sheet}</hierarchy>", close_xy=[(540, 1550)],
                    frames=[("reply", ["ok"])])
    r = M.chat({"text": "hello"}, PCtx(ph))
    assert r["popup_dismissed"] == "程序:Not now"


# ---------------- model tiers ----------------

UNKNOWN = _popup("Introducing Imagine", [("Try it now", "[102,1560][978,1704]"),
                                         ("Another time", "[102,1718][978,1862]")])
REMIND_XY = (540, 1790)


def test_unknown_popup_escalates_until_a_tier_heals(tmp_path, monkeypatch):
    # Fails if: unrecognized popups go straight to the owner (no model) / not in Qwen -> Codex order / stops when Qwen is unavailable / a cloud heal isn't logged to the mistake notebook
    got = []
    monkeypatch.setattr(MP, "_mistake", lambda *a: got.append(a[-1]))
    ph = PopupPhone(UNKNOWN, close_xy=[REMIND_XY], frames=[("reply", ["ok"])])
    ctx = PCtx(ph, {"codex": {"action": "tap", "index": 0, "why": "remind later = not now"}}, tmp=tmp_path)
    r = M.chat({"text": "hello"}, ctx)
    assert [c[0] for c in ctx.calls] == ["qwen", "codex"]
    assert r["popup_dismissed"] == "codex:Another time" and ph.sent == ["hello"]
    assert (540, 1632) not in ph.taps                 # "Try it now" never tapped
    assert got == ["codex:Another time"]
    task = ctx.calls[0][1]
    assert task.expect == "json" and task.consults == 0 and task.tools == "none"
    assert "0: Another time" in task.prompt and ": Try it now" not in task.prompt   # enable-type buttons stay off the list
    assert "Introducing Imagine" in task.prompt


def test_ladder_order_and_agy_gets_web():
    # Fails if: the escalation order changes (claude before agy inside the Claude priority window, agy before claude after it) / the agy tier lacks web (it refuses work offline, wasting the tier)
    from gideon.agents import enginepref as EP
    assert MP.LADDER == ("qwen", "codex", "agy", "claude")
    ph = PopupPhone(UNKNOWN)
    ctx = PCtx(ph)
    MP.heal(ph, UNKNOWN, lambda s: None, ctx, M._settle, GUARD, now=EP.claude_first_until() - 60)
    assert [(c[0], c[1].web) for c in ctx.calls] == [("qwen", False), ("codex", False), ("claude", False), ("agy", True)]
    ph2 = PopupPhone(UNKNOWN)
    ctx2 = PCtx(ph2)
    MP.heal(ph2, UNKNOWN, lambda s: None, ctx2, M._settle, GUARD, now=EP.claude_first_until() + 60)
    assert [(c[0], c[1].web) for c in ctx2.calls] == [("qwen", False), ("codex", False), ("agy", True), ("claude", False)]


def test_bad_choices_are_not_tapped_and_failed_readback_escalates(tmp_path):
    # Fails if: out-of-list / boolean indexes from the model are tapped; a tap without the chat page returning counts as healed; total-failure notification lacks title / screenshot / only says "won't open"
    ph = PopupPhone(UNKNOWN, close_xy=[])            # never closes, whatever is tapped
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 5}, "codex": {"action": "tap", "index": True},
                    "agy": {"action": "none", "why": "x"}, "claude": {"action": "tap", "index": "0"}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown, match="Introducing Imagine"):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [REMIND_XY] and ph.sent == []   # only claude's answer was valid; tapped but the read-back shows not healed
    title, body, cat = ctx.pushed[-1]
    assert cat == "muse.down" and "「Introducing Imagine」" in body and "截图附上" in body
    assert "claude:点了「Another time」聊天页没回来" in body and "qwen:index 5 不在清单里" in body
    (shot, cap), = ctx.images[-1]
    assert Path(shot).exists() and ph.shots == 1 and ph.events[-1] == "done"
    for f in tmp_path.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    xml, = tmp_path.glob("rq-1-*.xml")
    assert xml.read_text(encoding="utf-8") == UNKNOWN   # a real sample for future replay


def test_only_forbidden_buttons_means_no_model_and_alex_gets_title(tmp_path):
    # Fails if: with only "enable / talk" buttons a model is still called / they get tapped; the notification lacks the popup title
    pop = _popup("你的Muse现在可以讲话了", [("与Muse对话", "[102,1560][978,1704]"), ("立即开启", "[102,1718][978,1862]")])
    ph = PopupPhone(pop)
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert ctx.calls == [] and ph.taps == []
    assert "「你的Muse现在可以讲话了」" in ctx.pushed[-1][1] and "「与Muse对话」" in ctx.pushed[-1][1]


def test_other_app_dialog_is_never_tapped(tmp_path):
    # Fails if: "Not now" in a system / other app dialog (package isn't Meta AI) gets tapped
    pop = _popup("Allow Meta AI to record audio?", [("Not now", "[102,1718][978,1862]")],
                 pkg="com.android.permissioncontroller")
    ph = PopupPhone(pop, close_xy=[(540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == []


def test_login_page_is_not_healed(tmp_path):
    # Fails if: "Not now"-type buttons are tapped on a login page / a model is called (the owner should log in again)
    pop = _popup("Log in to Meta AI", [("Continue as Alex", "[102,1560][978,1704]"), ("Not now", "[102,1718][978,1862]")])
    ph = PopupPhone(pop, close_xy=[(540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown, match="登录失效"):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == [] and "重新登录" in ctx.pushed[-1][1]


def test_model_prompt_excludes_chat_bubbles():
    # Fails if: chat-bubble text (possibly private buyer / item details) reaches the model prompt
    sheet = _node("hatch-chat-view", kids=_node("hatch-message-user", kids=_node(text="my secret listing note")) +
                  _node(text="New: Imagine") + _node(clickable="true", bounds="[0,1500][1080,1600]",
                                                     kids=_node(text="Another time")))
    xml = f"<?xml version='1.0'?><hierarchy>{sheet}</hierarchy>"
    prompt = MP.build_prompt(MP.parse(xml), [])
    assert "my secret listing note" not in prompt and "New: Imagine" in prompt and "0: Another time" in prompt


@pytest.mark.parametrize("data, ok", [
    ({"action": "tap", "index": 0}, True), ({"action": "tap", "index": "0"}, True),
    ({"action": "tap", "index": 1}, False), ({"action": "tap", "index": -1}, False),
    ({"action": "tap", "index": True}, False), ({"action": "tap"}, False), ({"action": "click", "index": 0}, False),
    ({"action": "none"}, False), ("tap 0", False), ({"action": "tap", "index": "²"}, False),
    ({"action": "tap", "index": "٠"}, False),
])
def test_check_choice_only_accepts_listed_index(data, ok):
    # Fails if: the model's index is tapped unchecked (out of range / boolean / missing / other action)
    btn, why = MP.check_choice(data, MP.parse(UNKNOWN).safe)
    assert (btn is not None) == ok and (btn.label == "Another time" if ok else why)


@pytest.mark.parametrize("label", ["与Muse对话", "立即开启", "Turn on", "Try it", "Continue", "Allow", "允许", "拒绝",
                                   "Send", "Delete chat", "Subscribe", "Log in", "Get started", "Next", "Talk to Muse",
                                   "Discard", "OK", "Okay", "确定", "退出", "放弃", "Clear history", "Leave", "Report"])
def test_forbidden_labels_never_candidates(label):
    # Fails if: enable-feature / authorize / send / delete / login / Muse approval buttons end up on the model's list
    assert MP.candidates([MP.Button(label, (1, 1))]) == []


@pytest.mark.parametrize("label", ["以后再说", "Not now", "Maybe later", "跳过", "关闭", "No thanks", "Skip"])
def test_known_dismiss_labels(label):
    # Fails if: common "later"-type buttons aren't recognized by the code tier and a model is called needlessly
    p = MP.Popup(buttons=[MP.Button(label, (5, 5))])
    assert MP.known_dismiss(p) is not None


def test_snapshot_failure_never_raises(tmp_path):
    # Fails if: a failed screenshot / file write masks the original "won't open" error
    class Boom:
        def screenshot(self, path):
            raise OSError("adb gone")
    assert MP.snapshot(Boom(), "<hierarchy/>", "rq/../x", tmp_path) is None
    assert MP.snapshot(object(), "", "rq", tmp_path / "f" / "g") is None


def test_snapshot_keeps_only_recent(tmp_path, monkeypatch):
    # Fails if: old snapshots aren't deleted and the directory keeps growing
    monkeypatch.setattr(MP, "SNAP_KEEP", 2)
    ph = PopupPhone(UNKNOWN)
    for i in range(5):
        MP.snapshot(ph, UNKNOWN, f"rq-{i}", tmp_path)
    assert len(list(tmp_path.iterdir())) == 4


# ---------------- review regressions (round 1) ----------------

def test_danger_dialog_is_never_auto_tapped(tmp_path):
    # Fails if: "Cancel / OK" in a "delete this conversation?" confirm dialog is on the list (the model picking OK would really delete)
    pop = _popup("Delete this chat?", [("Cancel", "[102,1560][978,1704]"), ("OK", "[102,1718][978,1862]")])
    ph = PopupPhone(pop, close_xy=[(540, 1632), (540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == [] and "「Delete this chat?」" in ctx.pushed[-1][1]


def test_screen_changed_while_model_thinks_is_not_tapped():
    # Fails if: the popup changed / became another page during tens of seconds of thinking and the coordinates noted before the call are tapped anyway (could hit send / authorize)
    ph = PopupPhone(UNKNOWN, close_xy=[REMIND_XY])
    other = _popup("Something else", [("Send now", "[102,1718][978,1862]"), ("Not now", "[102,1400][978,1544]")])
    ctx = PCtx(ph)

    def agent(task, chain=()):
        ctx.calls.append((chain[0], task))
        ph.popup = other                              # the screen changed while thinking: the same coordinates now hold "Send now"
        return AgentResult(ok=True, backend=chain[0], text="", data={"action": "tap", "index": 0},
                           attempts=[Attempt(chain[0], "ok")])
    ctx.muse_agent = agent
    r = MP.heal(ph, UNKNOWN, lambda s: None, ctx, M._settle, GUARD)
    assert REMIND_XY not in ph.taps and not r.healed
    assert "qwen:选好「Another time」时屏已变,没点" in r.notes
    assert "0: Not now" in ctx.calls[1][1].prompt and ": Send now" not in ctx.calls[1][1].prompt   # the next tier sees the new screen


def test_heal_stops_when_screen_turns_into_login():
    # Fails if: after one tier's tap it became a login page and the next tier still taps "Not now" (the owner should log in again)
    login = _popup("Log in to continue", [("Not now", "[102,1718][978,1862]")])
    ph = PopupPhone(UNKNOWN)
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}, "codex": {"action": "tap", "index": 0}})
    ph.close_xy = {REMIND_XY}
    real_tap = ph.tap
    ph.tap = lambda x, y: (real_tap(x, y), setattr(ph, "popup", login))
    r = MP.heal(ph, UNKNOWN, lambda s: None, ctx, M._settle, GUARD)
    assert [c[0] for c in ctx.calls] == ["qwen"] and ph.taps == [REMIND_XY] and not r.healed
    assert any("不是挡路的弹窗" in n for n in r.notes)


def test_streaming_without_input_is_not_touched():
    # Fails if: the input box temporarily absent during generation is treated as a popup and buttons are tapped
    body = (_node("hatch-streaming-cursor") + _node(clickable="true", bounds="[0,1500][1080,1600]",
                                                    kids=_node(text="Not now")))
    ph = PopupPhone(f"<?xml version='1.0'?><hierarchy>{_node('hatch-chat-view', kids=body)}</hierarchy>",
                    close_xy=[(540, 1550)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}})
    with pytest.raises(M.BeforeEffectError, match="还在回上一句"):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == []


def test_clickable_wrapper_of_bubble_is_not_a_button():
    # Fails if: an outer tappable container wrapping a chat bubble uses the bubble text as its label, leaking it into the model prompt / list
    wrap = _node(clickable="true", bounds="[0,300][1080,900]",
                 kids=_node("hatch-message-assistant", kids=_node(text="buyer Alice said 12 Main St")))
    sheet = _node("hatch-chat-view", kids=wrap + _node(text="New feature") + _node(
        clickable="true", bounds="[0,1500][1080,1600]", kids=_node(text="Remind me later")))
    p = MP.parse(f"<?xml version='1.0'?><hierarchy>{sheet}</hierarchy>")
    assert [b.label for b in p.buttons] == ["Remind me later"]
    assert "Alice" not in MP.build_prompt(p, [])


@pytest.mark.parametrize("first, resend", [("failed", True), ("unknown", False), ("succeeded", False), (None, False)])
def test_image_notice_failure_falls_back_to_text(tmp_path, first, resend):
    # Fails if: a failed screenshot upload drops the whole notification so the owner gets nothing; the resend id collides with another request's first send (rq's resend = text-rq's first send);
    # the resent text still says "screenshot attached"; unknown outcomes (unknown / raised, maybe delivered) are resent too, causing duplicates
    ph = PopupPhone(UNKNOWN)
    ctx = PCtx(ph, tmp=tmp_path)
    sent = []

    def push(title, body, cat, request_id=None, images=()):
        sent.append((request_id, bool(images), body))
        if images and first is None:
            raise RuntimeError("receipt store down")
        return first if images else "succeeded"
    ctx.muse_push = push
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert sent[0][:2] == ("muse-down-down-rq-1", True)
    if resend:
        (rid, img, body), = sent[1:]
        assert rid == "muse-downtext-down-rq-1" and not img
        assert "截图没发出去" in body and "截图附上" not in body
    else:
        assert len(sent) == 1


def test_danger_title_only_in_content_desc_blocks_tapping(tmp_path):
    # Fails if: "Discard draft?" only on a non-tappable node's content-desc escapes the danger check and the code tier taps "Close", losing a draft
    title = ('<node text="" resource-id="" class="android.view.View" package="com.facebook.aura" '
             'content-desc="Discard draft?" clickable="false" bounds="[102,900][978,980]" />')
    pop = _popup("", [("Close", "[102,1718][978,1862]")], extra=title)
    ph = PopupPhone(pop, close_xy=[(540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == []


def test_same_button_on_a_different_popup_is_not_tapped():
    # Fails if: the pre-tap recheck compares only button text and coordinates: another popup with "Another time" in the same spot gets the old decision
    ph = PopupPhone(UNKNOWN, close_xy=[REMIND_XY])
    other = _popup("A totally different notice", [("Another time", "[102,1718][978,1862]")])
    ctx = PCtx(ph)

    def agent(task, chain=()):
        ctx.calls.append((chain[0], task))
        if len(ctx.calls) == 1:
            ph.popup = other
        return AgentResult(ok=True, backend=chain[0], text="", data={"action": "tap", "index": 0},
                           attempts=[Attempt(chain[0], "ok")])
    ctx.muse_agent = agent
    r = MP.heal(ph, UNKNOWN, lambda s: None, ctx, M._settle, GUARD)
    assert "qwen:选好「Another time」时屏已变,没点" in r.notes
    assert r.healed == "codex:Another time" and ph.taps == [REMIND_XY]   # the next tier sees the new screen and decides anew before tapping


def test_popup_gone_while_model_thinks_proceeds(tmp_path):
    # Fails if: the popup left by itself while the model thought and the pre-tap re-read shows the chat page, but _ready still reports "won't open" and doesn't send
    ph = PopupPhone(UNKNOWN, frames=[("reply", ["ok"])])
    ctx = PCtx(ph, tmp=tmp_path)

    def agent(task, chain=()):
        ctx.calls.append((chain[0], task))
        ph.popup = None
        return AgentResult(ok=True, backend=chain[0], text="", data={"action": "tap", "index": 0},
                           attempts=[Attempt(chain[0], "ok")])
    ctx.muse_agent = agent
    r = M.chat({"text": "hello"}, ctx)
    assert ph.sent == ["hello"] and r["popup_dismissed"] == "弹窗自己消失了" and REMIND_XY not in ph.taps


def test_snapshot_names_do_not_collide(tmp_path):
    # Fails if: rq/a and rq_a sanitize to the same name and the later snapshot overwrites the earlier
    ph = PopupPhone(UNKNOWN)
    MP.snapshot(ph, "<a/>", "rq/a", tmp_path)
    MP.snapshot(ph, "<b/>", "rq_a", tmp_path)
    assert len(list(tmp_path.glob("*.xml"))) == 2


def test_remind_me_later_is_program_tier():
    # Fails if: "Remind me tomorrow"-type buttons picked by the model in real runs still require a model call each time (the code tier should know them)
    for lab in ("Remind me tomorrow", "Remind me later", "稍后提醒"):
        assert MP.known_dismiss(MP.Popup(buttons=[MP.Button(lab, (5, 5))])) is not None


# ---------------- review regressions (round 3) ----------------

@pytest.mark.parametrize("label", ["Activate", "Grant access", "开通", "授权", "Link account", "Install", "Get it",
                                   "Set up", "Create", "Add to chat", "Let's go", "Learn more", "View", "Sure",
                                   "立即体验", "去看看"])
def test_more_enabling_labels_never_candidates(label):
    # Fails if: activate / authorize / install / claim / learn-more buttons can still be picked by the model and tapped
    assert MP.candidates([MP.Button(label, (1, 1))]) == []


def test_container_with_two_labels_is_not_a_button():
    # Fails if: one tappable container wraps both "later" and "enable feature" and is tapped at its center as a "later" button (might hit enable)
    def n(text="", clickable="false", bounds="[0,0][1080,100]", kids=""):
        return (f'<node text="{text}" resource-id="" class="android.view.View" package="com.facebook.aura" '
                f'content-desc="" clickable="{clickable}" bounds="{bounds}">{kids}</node>')
    box = n(clickable="true", bounds="[0,1500][1080,1900]",
            kids=n("以后再说", bounds="[0,1500][1080,1600]") + n("开启功能", bounds="[0,1700][1080,1800]"))
    p = MP.parse(f"<?xml version='1.0'?><hierarchy>{n('New', kids=box)}</hierarchy>")
    assert p.buttons == [] and MP.known_dismiss(p) is None


def test_prompt_masks_codes_and_emails():
    # Fails if: bare verification codes / emails on a verification page are sent to the cloud with the screen text
    pop = _popup("Your code is 482913, sent to alex@example.com", [("Another time", "[102,1718][978,1862]")])
    prompt = MP.build_prompt(MP.parse(pop), [])
    assert "482913" not in prompt and "alex@example.com" not in prompt and "<数字>" in prompt


@pytest.mark.parametrize("pkg_extra, shoot", [("", True), ("login", False), ("foreign", False)])
def test_screenshot_only_for_meta_ai_popup(tmp_path, pkg_extra, shoot):
    # Fails if: on failure the whole screen is always screenshotted to Feishu — even login pages (account) / screens mixed with other apps (lock screen, album)
    if pkg_extra == "login":
        pop = _popup("Log in to continue", [("Another time", "[102,1718][978,1862]")])
    elif pkg_extra == "foreign":
        pop = _popup("Introducing Imagine", [("Another time", "[102,1718][978,1862]")],
                     extra='<node text="Photos" package="com.android.systemui" clickable="false" bounds="[0,0][1,1]" />')
    else:
        pop = UNKNOWN
    ph = PopupPhone(pop)
    ctx = PCtx(ph, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert (ph.shots == 1) == shoot and bool(ctx.images[-1]) == shoot
    assert ("截图附上" in ctx.pushed[-1][1]) == shoot


def test_login_title_only_in_content_desc_is_login(tmp_path):
    # Fails if: a login title only on content-desc is treated as a popup and "Not now" tapped; the notification doesn't say to log in again
    title = ('<node text="" package="com.facebook.aura" content-desc="Log in to Meta AI" clickable="false" '
             'bounds="[102,900][978,980]" />')
    pop = _popup("", [("Not now", "[102,1718][978,1862]")], extra=title)
    ph = PopupPhone(pop, close_xy=[(540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown, match="登录失效"):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == [] and "重新登录" in ctx.pushed[-1][1]


def test_login_after_model_tap_is_reported_as_login(tmp_path):
    # Fails if: after a model-tier tap it became a login page, but the notification still says "won't open" based on the earlier screen
    login = _popup("Log in to continue", [("Another time", "[102,1718][978,1862]")])
    ph = PopupPhone(UNKNOWN, close_xy=[])
    real_tap = ph.tap
    ph.tap = lambda x, y: (real_tap(x, y), setattr(ph, "popup", login))
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown, match="登录失效"):
        M.chat({"text": "hello"}, ctx)
    assert "重新登录" in ctx.pushed[-1][1] and ph.shots == 0


def test_each_tier_rereads_screen_and_proceeds_if_popup_left():
    # Fails if: after a tier returns none / fails the screen isn't re-read; the popup had already left and later tiers judge the stale screen, finally misreporting "won't open"
    ph = PopupPhone(UNKNOWN, frames=[("reply", ["ok"])])
    ctx = PCtx(ph)

    def agent(task, chain=()):
        ctx.calls.append((chain[0], task))
        ph.popup = None                              # the popup left while qwen was thinking; qwen returns none
        return AgentResult(ok=True, backend=chain[0], text="", data={"action": "none"}, attempts=[Attempt(chain[0], "ok")])
    ctx.muse_agent = agent
    r = M.chat({"text": "hello"}, ctx)
    assert [c[0] for c in ctx.calls] == ["qwen"] and ph.sent == ["hello"] and r["popup_dismissed"] == "弹窗自己消失了"


def test_tapped_buttons_are_removed_from_later_tiers():
    # Fails if: useless buttons already tapped (incl. by the code tier) can be tapped again by the next tier (e.g. scheduling reminders repeatedly)
    two = _popup("Introducing Imagine", [("Another time", "[102,1718][978,1862]"), ("Hide", "[102,1400][978,1544]")])
    ph = PopupPhone(two, close_xy=[])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}, "codex": {"action": "tap", "index": 0},
                    "agy": {"action": "tap", "index": 0}, "claude": {"action": "tap", "index": 0}})
    MP.heal(ph, two, lambda s: None, ctx, M._settle, GUARD, tried=["Hide"])
    assert ph.taps == [REMIND_XY]                    # the "Hide" tapped by code isn't offered again; after qwen tapped "Another time" the list is empty
    assert ": Hide" not in ctx.calls[0][1].prompt and [c[0] for c in ctx.calls] == ["qwen"]


def test_title_falls_back_to_content_desc():
    # Fails if: a popup whose title is only on content-desc gets a notification without the title verbatim
    title = ('<node text="" package="com.facebook.aura" content-desc="Muse can now see photos" clickable="false" '
             'bounds="[102,900][978,980]" />')
    p = MP.parse(_popup("", [("Another time", "[102,1718][978,1862]")], extra=title))
    assert p.title == "Muse can now see photos"


def test_container_with_clickable_child_is_not_a_button():
    # Fails if: an outer tappable container that nests tappable child buttons is treated as a button (tapping its center might hit another control)
    def n(text="", clickable="false", bounds="[0,0][1080,100]", kids=""):
        return (f'<node text="{text}" resource-id="" class="android.view.View" package="com.facebook.aura" '
                f'content-desc="" clickable="{clickable}" bounds="{bounds}">{kids}</node>')
    box = n(clickable="true", bounds="[0,1000][1080,1900]",
            kids=n(clickable="true", bounds="[0,1700][1080,1800]", kids=n("Not now", bounds="[0,1700][1080,1800]")))
    p = MP.parse(f"<?xml version='1.0'?><hierarchy>{n('New', kids=box)}</hierarchy>")
    assert [(b.label, b.xy) for b in p.buttons] == [("Not now", (540, 1750))]


def test_mixed_foreign_nodes_block_all_taps(tmp_path):
    # Fails if: Meta AI's "Not now" is tapped while lock-screen / system nodes are on screen (might hit the lock screen or a system dialog)
    pop = _popup("Introducing Imagine", [("Not now", "[102,1718][978,1862]")],
                 extra='<node text="12:30" package="com.android.systemui" clickable="false" bounds="[0,0][1,1]" />')
    ph = PopupPhone(pop, close_xy=[(540, 1790)])
    ctx = PCtx(ph, {"qwen": {"action": "tap", "index": 0}}, tmp=tmp_path)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx)
    assert ph.taps == [] and ctx.calls == []
