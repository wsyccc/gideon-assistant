# -*- coding: utf-8 -*-
"""muse.chat: fake phone (renders uiautomator XML with the hatch-* resource-ids read on the real device),
fake archive, fake notifications; never touches the phone, the DB or Feishu.
Expected error / notification fragments and on-screen labels are Chinese by design (they match production strings and the Chinese app UI)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from html import escape
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import musechat as M
from gideon.connectors import musephoto as P
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)        # local Tuesday noon, outside check-in windows


def _node(rid="", text="", cls="android.view.View", bounds="[0,0][1080,100]", clickable="false", desc="", kids="",
          focused="false"):
    return (f'<node text="{escape(text)}" resource-id="{rid}" class="{cls}" content-desc="{escape(desc)}" '
            f'clickable="{clickable}" focused="{focused}" bounds="{bounds}">{kids}</node>')


GBOARD = "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"


def gboard_pinyin(chunk: str) -> str:
    """How Gboard in Chinese pinyin mode mangled English on the device: spellable words become Chinese characters ("Example Mall" -> 敖汉), periods / commas / colons go full-width,
    and unspellable words plus their period collapse to "。" (Gideon. -> 。)."""
    for a, b in (("Gideon. ", "。"), ("Example Mall", "敖汉"), (". ", "。"), (", ", "\uff0c"), (": ", "\uff1a")):
        chunk = chunk.replace(a, b)
    return chunk


class FakePhone(M.Phone):
    """frames: changes applied on each dump after tapping send: "stream" / ("reply", [paragraphs…]) / "approval"; the last state sticks.
    window: max paragraphs visible; anchor: "bottom" (viewport pinned to bottom, long replies push our message off screen) / "mine" (viewport rests on our message,
    the second half of the reply off screen — how the app behaves after reopening); login: opens on a login page."""

    def __init__(self, frames=(), *, history=(), window=99, login=False, max_input=10_000, draft="", deaf_taps=0,
                 anchor="bottom", ime=M.IME_OK, ime_stuck=False):
        self.ime, self.ime_stuck, self.ime_cmds = ime, ime_stuck, []   # ime_stuck: ime set has no effect (read-back unchanged)
        self.eats = False                                    # read-back says English keyboard, but typing still gets mangled (switched back after switching)
        self.msgs = [list(m) for m in history]
        self.frames, self.window, self.login, self.max_input = list(frames), window, login, max_input
        self.input, self.streaming, self.approval, self.sent = draft, False, False, []
        self.top, self.anchor, self.events, self.swipes = None, anchor, [], 0
        self.focused, self.deaf_taps = False, deaf_taps      # deaf_taps: the first few taps on the input box don't take focus (app just launched)

    def wake(self):
        self.events.append("wake")

    def open(self):
        self.events.append("open")

    def done(self):
        self.events.append("done")

    def tap(self, x, y):
        if (x, y) == (471, 795):                             # input box (position with keyboard up)
            if self.deaf_taps:
                self.deaf_taps -= 1
            else:
                self.focused = True
        if (x, y) == (960, 1065) and self.input:            # send button
            self.sent.append(self.input)
            self.msgs.append(["user", [self.input]])
            self.input = ""

    def type(self, chunk):
        if self.focused:
            if self.eats or M.ime_id(self.ime) != M.ime_id(M.IME_OK):   # Gboard pinyin mode mangles English (observed on device)
                chunk = gboard_pinyin(chunk)
            self.input = (self.input + chunk)[: self.max_input]

    def shell(self, cmd):
        if cmd == M.IME_GET:
            return (self.ime or "null") + "\n"
        if cmd.startswith("ime "):
            self.ime_cmds.append(cmd)
            if cmd.startswith("ime set ") and not self.ime_stuck:
                self.ime = cmd[8:]
                return f"Input method {cmd[8:]} selected for user #0"
        return ""

    def key(self, codes):
        self.events.append(codes)
        self.input = self.input[: max(0, len(self.input) - codes.split().count("KEYCODE_DEL"))]

    def swipe(self, x1, y1, x2, y2):
        self.swipes += 1
        if max(y1, y2) >= 719:                                # swiping on the input box / keyboard: no scroll (as on the device)
            return
        if y1 < 450:                                          # starting on the Muse avatar in the top bar: the swipe doesn't move (seen on the device)
            return
        n = len(self._flat())
        top = self._top()
        step = max(1, self.window - 1)
        self.top = max(0, top - step) if y2 > y1 else min(max(0, n - self.window), top + step)

    def _flat(self):
        return [(i, t) for i, (_, ts) in enumerate(self.msgs) for t in ts]

    def _top(self):
        if self.top is not None:
            return self.top
        flat = self._flat()
        if self.anchor == "mine" and self.sent and not self.streaming:
            return max(i for i, (m, _) in enumerate(flat) if self.msgs[m][0] == "user")
        return max(0, len(flat) - self.window)

    def _step(self):
        if not self.sent or not self.frames:
            return
        f = self.frames.pop(0)
        if f == "stream":
            self.streaming = True
        elif f == "approval":
            self.streaming, self.approval = False, True
        else:
            self.streaming = False
            if self.msgs[-1][0] == "muse":
                self.msgs[-1][1] = list(f[1])
            else:
                self.msgs.append(["muse", list(f[1])])

    def dump(self):
        self._step()
        if self.login:
            return "<?xml version='1.0'?><hierarchy>" + _node(text="Log in", cls="android.widget.Button",
                                                                  clickable="true") + "</hierarchy>"
        flat = self._flat()
        top = self._top()
        vis = flat[top:top + self.window]
        body, cur = "", None
        for row, (i, t) in enumerate(vis + [(None, None)]):
            if i != cur and cur is not None:
                role = self.msgs[cur][0]
                rid = "hatch-message-user" if role == "user" else "hatch-message-assistant"
                body += _node(rid, kids="".join(
                    _node(clickable="true", kids=_node(text=x[6:], cls="android.widget.TextView", bounds=b))
                    if x.startswith("[chip]") else _node(text=x, cls="android.widget.TextView", bounds=b)
                    for x, b in group))
            if i != cur:
                cur, group = i, []
            if t is not None:
                y = 300 + 60 * row + (top % 2) * 7            # coordinates move with the viewport
                group.append((t, f"[96,{y}][918,{y + 50}]"))
        if self.streaming:
            body += _node("hatch-streaming-cursor", desc="Muse,努力工作中") + _node("hatch-stop-button", clickable="true")
        if self.approval:
            body += _node(text="Allow once", cls="android.widget.Button", clickable="true")
            body += _node(text="Deny", cls="android.widget.Button", clickable="true")
        body += _node("hatch-message-input", self.input, "android.widget.EditText", "[180,719][762,871]", "true",
                      focused="true" if self.focused else "false")
        if self.input:
            body += _node("hatch-send-button", desc="发消息", cls="android.widget.Button", bounds="[888,993][1032,1137]",
                          clickable="true")
        return "<?xml version='1.0'?><hierarchy>" + _node("hatch-chat-view", kids=body) + "</hierarchy>"


class FakeArchive:
    def __init__(self, fail_get=False, down=False):
        self.rows, self.fail_get, self.down = [], fail_get, down

    def ping(self):
        if self.down:
            raise RuntimeError("psql: could not connect")

    def put(self, rid, role, body, status="", meta=None):
        if not any(r["rid"] == rid and r["role"] == role for r in self.rows):
            self.rows.append({"rid": rid, "role": role, "body": body, "status": status, "meta": meta or {}})

    def get(self, rid):
        return [r for r in self.rows if r["rid"] == rid]


class NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Ctx:
    def __init__(self, phone, *, actor="alex", busy="", archive=None):
        self.actor, self.request_id, self.run = actor, "rq-1", None
        self.now = lambda: NOW
        self.muse_phone, self.muse_archive = phone, archive or FakeArchive()
        self.muse_busy = lambda now: busy
        self.muse_lock, self.muse_sleep = NoLock(), lambda s: None
        self.pushed, self.push_rids = [], []
        self.muse_push = lambda title, body, cat, request_id=None: (
            self.pushed.append((title, body, cat)) or self.push_rids.append(request_id) or "succeeded")


def test_send_reads_reply_archives_and_locks_screen():
    # Fails if: no input read-back / no wait for completion (two identical reads) / no archive / no screen-off -> each fails
    ph = FakePhone(["stream", ("reply", ["po"]), ("reply", ["pong"])], history=[("muse", ["Hi"])])
    ctx = Ctx(ph)
    r = M.chat({"text": "Hi Muse,  reply with one word: pong"}, ctx)
    assert ph.sent == ["Hi Muse, reply with one word: pong"]
    assert r["reply"] == "pong" and r["reply_status"] == "done" and not r["truncated"]
    roles = [(x["role"], x["body"], x["status"]) for x in ctx.muse_archive.rows]
    assert roles == [("gideon", "Hi Muse, reply with one word: pong", "sent"), ("muse", "pong", "done")]
    assert ph.events[0] == "wake" and ph.events[-1] == "done"
    assert M.verify({}, r, ctx) == (True, {"archived_roles": ["gideon", "muse"], "reply_status": "done"})
    assert not ctx.pushed


def test_long_message_is_typed_in_chunks():
    # Fails if: no chunking (whole string in one input text) -> 1 chunk
    ph = FakePhone([("reply", ["ok"])])
    typed = []
    orig = ph.type
    ph.type = lambda c: typed.append(c) or orig(c)
    M.chat({"text": "word " * 60}, Ctx(ph))
    assert len(typed) == 4 and all(len(c) <= M.CHUNK for c in typed) and ph.sent == [("word " * 60).strip()]


def test_input_readback_mismatch_is_before_effect_and_clears():
    # Fails if: send tapped without reading back the input box -> a truncated half-sentence goes to Muse
    ph = FakePhone([("reply", ["x"])], max_input=10)
    with pytest.raises(BeforeEffectError, match="读回对不上"):
        M.chat({"text": "this is longer than ten"}, Ctx(ph))
    assert ph.sent == [] and ph.input == "" and ph.events[-1] == "done"


# ---------------- input method ----------------

def test_chinese_ime_is_switched_to_english_before_typing():
    # Fails if: IME not checked before typing -> Gboard pinyin mangles English into "敖汉" / "。", read-back mismatches and review reruns are wasted
    ph = FakePhone([("reply", ["ok"])], ime=GBOARD)
    r = M.chat({"text": "Hi Muse, this is Gideon. Pickup near Example Mall: ok"}, Ctx(ph))
    assert ph.sent == ["Hi Muse, this is Gideon. Pickup near Example Mall: ok"] and ph.ime == M.IME_OK
    assert r["ime_switched_from"] == "Gboard"


def test_english_ime_is_left_alone():
    # Fails if: ime set issued every time even when already AOSP English (redundant write) / "pkg/.Cls" and "pkg/pkg.Cls" treated as two IMEs
    ph = FakePhone([("reply", ["ok"])], ime="com.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME")
    r = M.chat({"text": "hello"}, Ctx(ph))
    assert ph.ime_cmds == [] and ph.sent == ["hello"] and "ime_switched_from" not in r


def test_ime_that_will_not_switch_is_before_effect_and_tells_alex():
    # Fails if: typing without reading back after ime set / failure to switch not reported -> Chinese IME types anyway, mismatch with no explanation
    ph = FakePhone([("reply", ["ok"])], ime=GBOARD, ime_stuck=True)
    ctx = Ctx(ph)
    with pytest.raises(M.ImeStuck, match="Gboard"):
        M.chat({"text": "hello"}, ctx)
    assert ph.sent == [] and ph.input == "" and "open" not in ph.events and ph.events[-1] == "done"
    assert ctx.pushed and ctx.pushed[0][0] == "Muse 输入法切不过去" and "Gboard" in ctx.pushed[0][1]
    assert any(c.startswith("ime set ") for c in ph.ime_cmds)


def test_null_ime_is_switched():
    # Fails if: no default IME ('null') is let through as the English keyboard
    assert M.ime_id("null\n") == "" and M.ime_readable("null\n") and M.ime_name("null") == "读不到"
    ph = FakePhone([("reply", ["ok"])], ime="")              # the fake phone reads back "null"
    M.chat({"text": "hello"}, Ctx(ph))
    assert any(c.startswith("ime set ") for c in ph.ime_cmds) and ph.sent == ["hello"]


@pytest.mark.parametrize("raw", ["", "error: device offline\n", "adb: no devices/emulators found"])
def test_unreadable_ime_setting_is_before_effect_without_switching(raw):
    # Fails if: unreadable settings (adb disconnect / timeout) still trigger ime set, and an unreadable read-back is reported to the owner as "can't switch"
    assert not M.ime_readable(raw)
    ph = FakePhone([("reply", ["ok"])])
    ph.shell = lambda cmd: raw
    ctx = Ctx(ph)
    with pytest.raises(BeforeEffectError, match="读不到手机输入法") as e:
        M.chat({"text": "hello"}, ctx)
    assert not isinstance(e.value, M.ImeStuck) and ph.sent == [] and "open" not in ph.events and not ctx.pushed


def test_ime_readback_lost_after_switch_is_not_reported_as_stuck():
    # Fails if: adb drops after ime set and the unreadable read-back is reported to the owner as "IME can't be switched"
    ph = FakePhone([("reply", ["ok"])], ime=GBOARD)
    real = ph.shell
    ph.shell = lambda cmd: "error: device offline" if ph.ime_cmds and cmd == M.IME_GET else real(cmd)
    ctx = Ctx(ph)
    with pytest.raises(BeforeEffectError, match="读不回") as e:
        M.chat({"text": "hello"}, ctx)
    assert not isinstance(e.value, M.ImeStuck) and ph.sent == [] and not ctx.pushed


def test_ime_stuck_and_screen_on_are_two_separate_notices():
    # Fails if: two notifications share muse-down-<rid> and the executor swallows the second (phone may stay on) as a replay
    ph = FakePhone([("reply", ["ok"])], ime=GBOARD, ime_stuck=True)

    def bad_done():
        raise RuntimeError("熄屏后读回仍是 Awake")
    ph.done = bad_done
    ctx = Ctx(ph)
    with pytest.raises(M.ImeStuck):
        M.chat({"text": "hello"}, ctx)
    assert [p[0] for p in ctx.pushed] == ["Muse 输入法切不过去", "Muse 用完手机没熄屏"]
    assert len(set(ctx.push_rids)) == 2


def test_readback_sample_is_privacy_masked():
    # Fails if: read-back samples skip the privacy gate -> phone / email typed into the input box land verbatim in receipts and failure cards
    got = "Hi Muse，call 604-555-1234 or mail a.b@example.com 敖汉"
    r = M.readback_why("Hi Muse, call me", got, "Gboard")
    assert "604-555-1234" not in r and "a.b@example.com" not in r and "[已隐藏]" in r and r.startswith("疑似输入法")
    assert f"读回 {len(got)}" in r                             # length reports the raw read-back, not the masked one


def test_readback_sample_masks_fullwidth_email():
    # Fails if: masking only matches half-width -> a full-width email mangled by the IME (alice＠example．com) lands verbatim in the receipt
    r = M.readback_why("mail alice@example.com", "mail alice\uff20example\uff0ecom", "Gboard")
    assert "alice" not in r and "[已隐藏]" in r


def test_masked_ascii_truncation_is_not_called_ime():
    # Fails if: non-English chars are detected on the masked sample -> the Chinese in "[已隐藏]" makes pure-ASCII truncation look like IME mangling
    typed = "Hi Muse, pickup is at 123 Main Street, see you"
    r = M.readback_why(typed, typed[:40], "AOSP 英文键盘")
    assert r.startswith("读回少了后半截") and "[已隐藏]" in r


def test_notice_ids_do_not_collide_across_requests():
    # Fails if: suffix concatenation -> request x's screen-off alert and request x-screen's login alert share an id and the latter is rejected
    seen = []

    class C:
        def __init__(self, rid):
            self.request_id = rid
            self.muse_push = lambda t, b, c, request_id=None: seen.append(request_id) or "ok"
    M._tell_alex(C("x"), "a", "b", key="screen")
    M._tell_alex(C("x-screen"), "a", "b")
    M._tell_alex(C("x"), "a", "b")
    assert len(set(seen)) == 3


# Shape of a real listing-review prompt (start of publish.review_prompt + pickup landmark in the copy); read-back mangled as Gboard pinyin did
PROMPT_1207 = ("Hi Muse, this is Gideon. Alex approved the Facebook Marketplace listing below (ref idle-941539d0). "
               "Please only review it now: do NOT publish. LISTING: TITLE: Clip-on lamp holder, pickup near Example Mall")


def test_readback_mismatch_reason_shows_ime_and_sample():
    # Fails if: a read-back mismatch reports only two numbers like "813->651" -> IME mangling isn't recognizable
    ph = FakePhone([("reply", ["ok"])])
    ph.eats = True                                          # IME reads back as English keyboard but typing is still mangled (fallback: the reason must still be visible)
    with pytest.raises(BeforeEffectError) as e:
        M.chat({"text": PROMPT_1207}, Ctx(ph))
    msg = str(e.value)
    assert "疑似输入法" in msg[:120] and "敖汉" in msg[:120] and "。" in msg[:120]   # the reason is visible even when callers cut to 120 chars
    assert "读回前 80 字「Hi Muse,this is 。Alex approved" in msg and ph.sent == [] and ph.input == ""   # sample is NFKC-normalized


@pytest.mark.parametrize("got,why", [
    (gboard_pinyin(PROMPT_1207), "疑似输入法"), (PROMPT_1207[:50], "后半截"), ("", "空的"),
    (PROMPT_1207.replace("Muse", "Mose"), "与原文不同"),
])
def test_readback_why_classifies(got, why):
    # Fails if: misclassified (Chinese read-back reported as truncation / truncation as IME) or sample longer than 80 chars
    r = M.readback_why(PROMPT_1207, got, "Gboard")
    assert r.startswith(why) or why in r.split(";")[0]
    assert len(r.split("读回前 80 字「", 1)[1]) <= 81


def test_leftover_draft_is_left_alone():
    # Fails if: the owner's unsent draft in the app is deleted before typing / or our text is appended to it and sent
    ph = FakePhone([("reply", ["ok"])], draft="alex's draft")
    with pytest.raises(BeforeEffectError, match="草稿"):
        M.chat({"text": "hello"}, Ctx(ph))
    assert ph.sent == [] and ph.input == "alex's draft"


def test_send_not_taking_effect_with_same_text_in_history_is_unknown():
    # Fails if: sending is confirmed only by "the same text is on screen" -> when send didn't work, an old reply to that text in history is taken as this one's
    ph = FakePhone([("reply", ["new"])], history=[("user", ["hello"]), ("muse", ["old reply"])])
    orig = ph.tap
    ph.tap = lambda x, y: None if (x, y) == (960, 1065) else orig(x, y)      # tapping send does nothing; text stays in the input box
    ctx = Ctx(ph)
    with pytest.raises(RemoteOutcomeUnknown):
        M.chat({"text": "hello"}, ctx)
    assert ctx.muse_archive.rows == []


def test_screen_not_off_is_reported_not_swallowed():
    # Fails if: a failed screen-off read-back is swallowed -> the phone stays on and nobody knows
    ph = FakePhone([("reply", ["ok"])])

    def bad_done():
        raise RuntimeError("熄屏后读回仍是 Awake")
    ph.done = bad_done
    ctx = Ctx(ph)
    r = M.chat({"text": "hello"}, ctx)
    assert r["screen_off"] is False and ctx.pushed[-1][0] == "Muse 用完手机没熄屏"
    ph2 = FakePhone(login=True)
    ph2.done = bad_done
    ctx2 = Ctx(ph2)
    with pytest.raises(M.MuseDown):
        M.chat({"text": "hello"}, ctx2)
    assert [p[0] for p in ctx2.pushed] == ["Muse 登录失效", "Muse 用完手机没熄屏"]


def test_repeated_paragraphs_do_not_stop_scrolling_early():
    # Fails if: "bottom" is judged by paragraph text -> two screens with identical paragraphs stop early, the rest is lost and reported as complete
    paras = ["same", "same", "same", "same", "end"]
    ph = FakePhone(["stream", ("reply", paras), ("reply", paras)], window=2, anchor="mine")
    r = M.chat({"text": "repeat please"}, Ctx(ph))
    assert r["reply"].split("\n")[-1] == "end"


def test_input_without_focus_is_retapped_then_typed():
    # Fails if: typing right after one tap without reading back focus -> text typed into nowhere (read-back 0)
    ph = FakePhone([("reply", ["ok"])], deaf_taps=2)
    assert M.chat({"text": "hello"}, Ctx(ph))["reply"] == "ok" and ph.sent == ["hello"]


def test_input_never_focused_is_before_effect():
    # Fails if: typing / tapping send continues without focus
    ph = FakePhone([("reply", ["ok"])], deaf_taps=99)
    with pytest.raises(BeforeEffectError, match="焦点"):
        M.chat({"text": "hello"}, Ctx(ph))
    assert ph.sent == [] and ph.events[-1] == "done"


def test_flaky_dump_is_retried():
    # Fails if: one failed dump (empty XML) is taken as a read-back mismatch -> needless failure
    ph = FakePhone([("reply", ["ok"])])
    real, n = ph.dump, [0]

    def flaky():
        n[0] += 1
        return "ERROR: could not get idle state" if n[0] in (2, 4) else real()
    ph.dump = flaky
    assert M.chat({"text": "hello"}, Ctx(ph))["reply"] == "ok"


def test_long_reply_scrolls_up_and_merges():
    # Fails if: when our message is pushed off screen only the visible part is taken -> reply missing its start
    paras = [f"para {i}" for i in range(7)]
    ph = FakePhone(["stream", ("reply", paras), ("reply", paras)], window=3)
    r = M.chat({"text": "tell me a story"}, Ctx(ph))
    assert r["reply"].split("\n") == paras and not r["truncated"]


def test_long_reply_below_screen_scrolls_down_and_merges():
    # Fails if: with the viewport resting on our message only one screen is read -> only paragraph 1 is taken as complete
    paras = [f"para {i}" for i in range(9)]
    ph = FakePhone(["stream", ("reply", paras), ("reply", paras)], window=4, anchor="mine",
                   history=[("user", ["old q"]), ("muse", ["old answer"])])
    r = M.chat({"text": "tell me a story"}, Ctx(ph))
    assert r["reply"].split("\n") == paras and not r["truncated"]


def test_unreadable_screen_while_scrolling_down_is_truncated_not_bottom():
    # Fails if: dumps fail repeatedly while scrolling and two empty-screen sigs compare equal as "bottom" -> half a reply archived with truncated=false
    paras = [f"para {i}" for i in range(9)]
    ph = FakePhone(["stream", ("reply", paras), ("reply", paras)], window=4, anchor="mine",
                   history=[("user", ["old q"]), ("muse", ["old answer"])])
    real = ph.dump
    ph.dump = lambda: "ERROR: could not get idle state" if ph.swipes else real()
    r = M.chat({"text": "tell me a story"}, Ctx(ph))
    assert r["truncated"] and r["reply"].split("\n") != paras


def test_reply_that_never_ends_scrolling_is_truncated():
    # Fails if: reaching the scroll limit without the bottom is still treated as complete
    paras = [f"para {i}" for i in range(80)]
    ph = FakePhone(["stream", ("reply", paras), ("reply", paras)], window=3, anchor="mine")
    r = M.chat({"text": "tell me a story"}, Ctx(ph))
    assert r["truncated"] and r["reply"].startswith("para 0")


@pytest.mark.parametrize("text,why", [
    ("", "为空"), ("你好 Muse", "ASCII"), ("meet at 123 Main Street", "隐私闸"), ("call 604-555-1234", "隐私闸"),
    ("50%sale", "%s"), ("x" * 1501, "超过"),
    ("reply with PRICE: <number>", "尖括号"),     # the app swallows <…> from bubbles, so our message isn't recognized
])
def test_bad_text_rejected_before_touching_phone(text, why):
    # Fails if: any text gate is removed -> Chinese / address / phone goes to Muse (or garbled text is typed)
    ph = FakePhone()
    with pytest.raises(BeforeEffectError, match=why):
        M.chat({"text": text}, Ctx(ph))
    assert ph.events == []


@pytest.mark.parametrize("profile", ["wrong", "switched", "revoked", "muse"])
def test_private_pickup_requires_muse_profile(monkeypatch, profile):
    # Unknown chat identity, or switching to another chat after typing: send must not be tapped and the input box must be cleaned up.
    from gideon.idle import buyers

    address = "1234 Pine Road, Example City"
    text = f"Private pickup address: {address}."
    monkeypatch.setattr(buyers, "relay_deal_pickup", lambda *_: "" if profile == "revoked" and ph.input else address)

    class PrivatePhone(FakePhone):
        def dump(self):
            xml = super().dump()
            if profile == "wrong" or (profile == "switched" and self.input):
                return xml
            return xml.replace("</hierarchy>", _node(cls="android.widget.Button", desc="打开Muse的主页",
                                                     clickable="true") + "</hierarchy>")

    ph = PrivatePhone([("reply", ["OK"])])
    ctx = Ctx(ph)
    ctx.request_id = "idle-ask-" "ask-" "1234abcd-approved-3-0"
    if profile == "muse":
        assert M.chat({"text": text}, ctx)["reply"] == "OK"
    else:
        with pytest.raises(BeforeEffectError, match="隐私闸" if profile == "revoked" else "Muse 会话身份"):
            M.chat({"text": text}, ctx)
        assert not ph.sent and not ph.input


def test_only_alex():
    # Fails if: actor isn't checked -> Sam could also tell Muse to act on Marketplace
    ph = FakePhone()
    with pytest.raises(BeforeEffectError, match="只认 Alex"):
        M.chat({"text": "hi"}, Ctx(ph, actor="sam"))
    assert ph.events == []


def test_checkin_window_blocks():
    # Fails if: check-in windows aren't checked -> Muse grabs the phone mid check-in phase1
    ph = FakePhone()
    with pytest.raises(BeforeEffectError, match="不动手机"):
        M.chat({"text": "hi"}, Ctx(ph, busy="wukong 打卡阶段 1 时段"))
    assert ph.events == []


def test_login_screen_tells_alex_and_sends_nothing():
    # Fails if: login page not recognized / not notified -> silent failure; the owner doesn't know to log in again
    ph = FakePhone(login=True)
    ctx = Ctx(ph)
    with pytest.raises(M.MuseDown, match="登录失效"):
        M.chat({"text": "hi"}, ctx)
    assert ph.sent == [] and ctx.pushed and ctx.pushed[0][2] == "muse.down" and "重新登录" in ctx.pushed[0][1]
    assert ph.events[-1] == "done"


def test_still_streaming_previous_is_before_effect_without_notify():
    # Fails if: typing while Muse is still answering -> interleaved messages; or a false "won't open" disturbs the owner
    ph = FakePhone()
    ph.streaming = True
    ctx = Ctx(ph)
    with pytest.raises(BeforeEffectError, match="还在回上一句"):
        M.chat({"text": "hi"}, ctx)
    assert ph.sent == [] and not ctx.pushed


def test_suggestion_chip_is_not_reply_text_and_not_tapped():
    # Fails if: tappable options are treated as body text ("Yes, run the check" mixed into the reply) / or tapped for the owner
    ph = FakePhone(["stream", ("reply", ["Needs Alex's approval first.", "[chip]Yes, run the check"]),
                    ("reply", ["Needs Alex's approval first.", "[chip]Yes, run the check"])])
    ctx = Ctx(ph)
    r = M.chat({"text": "run scrub_outbound please"}, ctx)
    assert r["reply"] == "Needs Alex's approval first." and r["suggestions"] == ["Yes, run the check"]
    assert ctx.muse_archive.rows[-1]["meta"]["suggestions"] == ["Yes, run the check"]
    assert len(ph.sent) == 1


def test_approval_prompt_is_not_tapped():
    # Fails if: "Allow once" is tapped on sight -> Gideon approves Muse's tool call for the owner
    ph = FakePhone(["stream", "approval"])
    taps = []
    orig = ph.tap
    ph.tap = lambda x, y: taps.append((x, y)) or orig(x, y)
    r = M.chat({"text": "check this with Elsa"}, Ctx(ph))
    assert r["reply_status"] == "approval" and "等待允许" in r["reply"]
    assert len(taps) == 2                       # only the input box and send were tapped


def test_reply_timeout_archives_partial_without_telling_alex():
    # Fails if: timeouts aren't archived -> gaps in the conversation; or each timeout DMs the owner -> a noisy "Muse didn't finish · nothing to do" card:
    # a single incomplete reply only goes to the caller (reply_status=timeout); the next peek / question fills it in; repeated stalls are reported by the caller
    ph = FakePhone(["stream"])
    ctx = Ctx(ph)
    r = M.chat({"text": "hi"}, ctx)
    assert r["reply_status"] == "timeout" and r["ok"] is True
    assert not ctx.pushed and "notified" not in r
    assert [x["role"] for x in ctx.muse_archive.rows] == ["gideon", "muse"]
    assert ctx.muse_archive.rows[-1]["status"] == "timeout"


def test_screen_off_retries_once_before_telling_alex():
    # Fails if: the first failed screen-off read-back DMs the owner -> a single adb glitch disturbs them (self-healable issues aren't sent)
    # The second attempt uses done_again (read back first, only the SLEEP key), never the full done again (its power-key fallback may turn a just-off screen on)
    ph = FakePhone([("reply", ["ok"])])
    tries = []

    def bad_done():
        tries.append("done")
        raise RuntimeError("熄屏后读回 读不到 mWakefulness")
    ph.done = bad_done
    ph.done_again = lambda: tries.append("again")
    ctx = Ctx(ph)
    r = M.chat({"text": "hello"}, ctx)
    assert tries == ["done", "again"] and r.get("screen_off", True) is not False and not ctx.pushed


def test_remaining_muse_alerts_say_what_alex_should_do():
    # Fails if: alerts don't say what the owner must do -> the outlet falls back to "nothing for you to do" and the card shows a green "nothing to do"
    from gideon import plainout
    ph = FakePhone([("reply", ["ok"])], ime=GBOARD, ime_stuck=True)

    def bad_done():
        raise RuntimeError("熄屏后读回仍是 Awake")
    ph.done = bad_done
    ctx = Ctx(ph)
    with pytest.raises(M.ImeStuck):
        M.chat({"text": "hello"}, ctx)
    assert [p[0] for p in ctx.pushed] == ["Muse 输入法切不过去", "Muse 用完手机没熄屏"]
    for _, body, _ in ctx.pushed:
        assert "要你做什么:" in body and body.index("要你做什么:") < body.index("request_id")
        assert not plainout._todo(body, False).startswith("不用你做")


def test_sent_but_not_seen_is_unknown():
    # Fails if: an unconfirmed send is recorded as failed -> the caller would resend
    ph = FakePhone()
    orig = ph.tap
    ph.tap = lambda x, y: setattr(ph, "input", "") if (x, y) == (960, 1065) else orig(x, y)   # sent but no bubble appeared
    with pytest.raises(RemoteOutcomeUnknown):
        M.chat({"text": "hi"}, Ctx(ph))


def test_verify_fails_when_archive_missing_reply():
    # Fails if: verify checks only the result without reading back the DB -> succeeded reported even if archiving didn't land
    ctx = Ctx(FakePhone())
    ctx.muse_archive.put("rq-1", "gideon", "hi", "sent")
    assert M.verify({}, {"sent": "hi"}, ctx)[0] is False
    ctx.muse_archive.put("rq-1", "muse", "yo", "done")
    assert M.verify({}, {"sent": "hi"}, ctx)[0] is True
    assert M.verify({}, {"sent": "other"}, ctx)[0] is False


def test_shell_arg_escapes_for_device_shell():
    # Fails if: spaces / single quotes aren't escaped -> the phone's sh splits the text or errors
    assert M.shell_arg("it's a test") == "'it'\\''s%sa%stest'"


def test_parse_real_ids():
    # Fails if: wrong resource-ids -> Muse's reply can't be read
    xml = FakePhone(history=[("user", ["q"]), ("muse", ["a", "b"])]).dump()
    s = M.parse(xml)
    assert s.chat and s.input_xy and [m.role for m in s.msgs] == ["user", "muse"]
    assert M.reply_after(s, "q") == (True, ["a", "b"])
    assert M.parse("ERROR: could not get idle state") == M.Screen()


def test_stitch_overlap():
    # Fails if: merging doesn't dedupe -> overlapping paragraphs repeat; no overlap not reported -> missed paragraphs go unnoticed
    assert M.stitch(["a", "b", "c", "d"], ["c", "d", "e"]) == (["a", "b", "c", "d", "e"], True)
    assert M.stitch(["a"], ["x"]) == (["a", "x"], False)
    assert M.stitch([], ["x"]) == (["x"], True)


def test_archive_down_is_before_effect_and_phone_untouched():
    # Fails if: the archive DB isn't probed before sending -> messages go out while the NAS is down, and archiving later fails as unknown
    ph = FakePhone([("reply", ["ok"])])
    with pytest.raises(BeforeEffectError, match="连不上"):
        M.chat({"text": "hi"}, Ctx(ph, archive=FakeArchive(down=True)))
    assert ph.events == [] and ph.sent == []


def test_wake_failure_still_turns_screen_off():
    # Fails if: wake is outside the cleanup scope -> on unlock / portrait-check failure the phone stays on (even unlocked) unattended
    ph = FakePhone()

    def bad_wake():
        ph.events.append("wake")
        raise BeforeEffectError("手机唤醒 / 解锁失败:竖屏锁定失败")
    ph.wake = bad_wake
    with pytest.raises(BeforeEffectError, match="唤醒"):
        M.chat({"text": "hi"}, Ctx(ph))
    assert ph.events == ["wake", "done"]


@pytest.mark.parametrize("setup", ["no_apps", "bad_json", "bad_due"])
def test_checkin_busy_fails_closed_when_schedule_unreadable(tmp_path, setup):
    # Fails if: a missing / broken schedule silently counts as idle -> the phone may be grabbed during check-in
    apps, state = tmp_path / "apps", tmp_path / "state"
    apps.mkdir()
    state.mkdir()
    if setup != "no_apps":
        (apps / "wukong.json").write_text('{"phase1_start": {"weekday": "Tue", "hour": 3}, "phase1_window_seconds": 7200}')
    if setup == "bad_json":
        (apps / "wandou.json").write_text("{not json")
    if setup == "bad_due":
        (state / "wukong_phase2_due.txt").write_text("garbage")
    noon = datetime(2026, 11, 10, 12, 0, tzinfo=M.TZ)
    assert "读" in M.checkin_busy(noon, apps_dir=apps, state_dir=state)


def test_checkin_busy_reads_real_app_json(tmp_path):
    # Fails if: the schedule is hard-coded / time zone wrong / phase2 bookings ignored -> grabs the check-in phone
    van = M.TZ
    assert "wukong" in M.checkin_busy(datetime(2026, 11, 10, 3, 30, tzinfo=van), state_dir=tmp_path)   # Tuesday 03:30
    assert "wukong" in M.checkin_busy(datetime(2026, 11, 10, 2, 45, tzinfo=van), state_dir=tmp_path)   # 30 minutes before
    assert "wandou" in M.checkin_busy(datetime(2026, 11, 11, 23, 0, tzinfo=van), state_dir=tmp_path)   # Wednesday 23:00
    assert M.checkin_busy(datetime(2026, 11, 10, 12, 0, tzinfo=van), state_dir=tmp_path) == ""
    due = datetime(2026, 11, 12, 4, 0, tzinfo=van)
    (tmp_path / "wukong_phase2_due.txt").write_text(str(int(due.timestamp())))
    assert "阶段 2" in M.checkin_busy(datetime(2026, 11, 12, 5, 0, tzinfo=van), state_dir=tmp_path)
    assert M.checkin_busy(datetime(2026, 11, 12, 9, 0, tzinfo=van), state_dir=tmp_path) == ""


def test_device_lock_busy_is_before_effect(tmp_path):
    # Fails if: lock acquisition blocks / no lock taken -> taps the phone concurrently with check-in
    import fcntl
    p = tmp_path / "device.lock"
    with open(p, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(BeforeEffectError, match="占用"):
            with M.DeviceLock(p):
                pass
    with M.DeviceLock(p):
        pass


def test_registered_write_capability_with_verify():
    # Fails if: muse.chat has no registered verify / isn't a write capability / wrong expert
    cap = next(c for c in C.registry().capabilities if c.id == "muse.chat")
    assert cap.kind == "write" and cap.verify and cap.expert == "gideon-muse" and list(cap.runs_on) == ["server"]


def test_executor_replay_does_not_resend(tmp_path, monkeypatch):
    # Fails if: the same request_id sends again (executor receipt didn't block it)
    ph = FakePhone([("reply", ["pong"])] * 3)
    ar = FakeArchive()
    monkeypatch.setattr(M, "AdbPhone", lambda ctx: ph)
    monkeypatch.setattr(M, "default_archive", lambda: ar)
    monkeypatch.setattr(M, "checkin_busy", lambda now: "")
    monkeypatch.setattr(M, "DeviceLock", NoLock)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    ex = Executor(C.registry(), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", allow_disabled=True,
                  allow_any_host=True, now=lambda: NOW)
    a = ex.execute("muse.chat", {"text": "ping"}, principal_kind="cli", principal_id="alex", request_id="rq-9")
    assert a.status == "succeeded", a.as_dict()
    b = ex.execute("muse.chat", {"text": "ping"}, principal_kind="cli", principal_id="alex", request_id="rq-9")
    assert b.receipt.replayed and ph.sent == ["ping"]


def test_before_effect_error_after_send_becomes_unknown():
    # Fails if: a BeforeEffectError raised after tapping send propagates as-is -> the executor records failed and the caller resends
    class BadArchive(FakeArchive):
        def put(self, *a, **k):
            raise BeforeEffectError("归档写不进")
    ph = FakePhone([("reply", ["ok"])])
    with pytest.raises(RemoteOutcomeUnknown):
        M.chat({"text": "hi"}, Ctx(ph, archive=BadArchive()))
    assert ph.sent == ["hi"]


def test_input_cleared_but_no_new_bubble_with_same_text_in_history_is_unknown():
    # Fails if: confirmation only checks "text on screen + input empty" -> when the send is swallowed (no new bubble) an old reply to the same text is taken as this one's
    ph = FakePhone([("reply", ["new"])], history=[("user", ["hello"]), ("muse", ["old reply"])])
    orig = ph.tap
    ph.tap = lambda x, y: setattr(ph, "input", "") if (x, y) == (960, 1065) else orig(x, y)
    ctx = Ctx(ph)
    with pytest.raises(RemoteOutcomeUnknown):
        M.chat({"text": "hello"}, ctx)
    assert ctx.muse_archive.rows == []


@pytest.mark.parametrize("power,ok", [("  mWakefulness=Asleep\n", True), ("  mWakefulness=Dozing\n", True),
                                      ("  mWakefulness=Dreaming\n", False),
                                      ("  mWakefulness=Awake\n", False), ("error: no devices/emulators found", False)])
def test_adbphone_done_requires_real_readback(monkeypatch, power, ok):
    # Fails if: only "no Awake in output" is checked -> adb disconnect / dumpsys errors count as screen off
    monkeypatch.setenv("SLEEP_SCALE", "0")
    calls = []

    def run(argv, input=None, timeout=60):
        calls.append(argv)
        return 0, (power if argv[-1] == "dumpsys power" else ""), ""

    class C:
        pass
    c = C()
    c.run = run
    ph = M.AdbPhone(c)
    ph.done()                                   # never woken: phone untouched
    assert calls == []
    ph.woke = True
    if ok:
        ph.done()
    else:
        with pytest.raises(Exception, match="熄屏后读回"):
            ph.done()
    assert all(a[:3] == ["env", "ADB_MDNS=0", M.adb_bin()] for a in calls)


@pytest.mark.parametrize("reads,keys,ok", [
    (["mWakefulness=Asleep"], [], True),                                    # the first read-back just glitched: press no more keys
    (["mWakefulness=Awake", "mWakefulness=Asleep"], ["223"], True),         # still on: only SLEEP
    (["error: no devices", "mWakefulness=Dozing"], ["223"], True),
    (["mWakefulness=Awake", "mWakefulness=Awake"], ["223"], False),
    (["mWakefulness=Awake", "error: closed"], ["223"], False),
    (["mWakefulness=Dreaming", "mWakefulness=Dreaming"], ["223"], False),   # screensaver on != screen off
])
def test_adbphone_done_again_never_presses_power(monkeypatch, reads, keys, ok):
    # Fails if: the screen-off retry goes through sleep_screen again -> its power-key (26) fallback turns a just-off screen on; or keys are pressed although it was already off
    # (regression test)
    monkeypatch.setenv("SLEEP_SCALE", "0")
    reads = list(reads)
    pressed, stayon = [], []

    def run(argv, input=None, timeout=60):
        cmd = argv[-1]
        if cmd == "svc power stayon false":
            stayon.append(len(pressed))
        if cmd == "dumpsys power":
            return 0, reads.pop(0), ""
        if cmd.startswith("input keyevent"):
            pressed.append(cmd.split()[-1])
        return 0, "", ""

    class C:
        pass
    c = C()
    c.run = run
    ph = M.AdbPhone(c)
    ph.woke = True
    if ok:
        ph.done_again()
    else:
        with pytest.raises(Exception, match="熄屏后读回"):
            ph.done_again()
    assert pressed == keys and not reads
    assert stayon == [0]                        # release stay-awake first (the first attempt may have dropped before releasing), then read back / send the key


# ---------- peek: read-only, what Muse said after a given message ----------
PUB = "Hi Muse, please publish it (ref idle-0a1b2c3d)"


def test_peek_reads_reply_after_sent_without_typing_and_locks_screen():
    # Fails if: peek types / taps send, or doesn't turn the screen off, or can't read Muse paragraphs after our message
    ph = FakePhone(history=[("muse", ["old"]), ("user", [PUB]), ("muse", ["LINK: https://www.facebook.com/marketplace/item/123/",
                                                                         "TITLE: Lamp", "PRICE: 20"])])
    typed = []
    ph.type = lambda c: typed.append(c)
    r = M.peek(PUB, Ctx(ph))
    assert r["found"] and "marketplace/item/123" in r["reply"] and "old" not in r["reply"] and r["status"] == "done"
    assert not typed and not ph.sent and ph.events[0] == "wake" and ph.events[-1] == "done" and r["screen_off"]


def test_peek_not_finding_own_sentence_returns_no_reply():
    # Fails if: when our message isn't in the chat, other Muse paragraphs on screen are taken as the reply (an old listing's link would be taken as this one's)
    ph = FakePhone(history=[("user", ["something else"]), ("muse", ["LINK: https://www.facebook.com/marketplace/item/9/"])])
    r = M.peek(PUB, Ctx(ph))
    assert not r["found"] and r["reply"] == ""


SHEET_1207 = (Path(__file__).parent / "fixtures" / "muse_approval_edit_1207.xml").read_text()


class SheetPhone(FakePhone):
    """Real MI 6 dump: an approval sheet for a price change covers the chat (hatch-chat-view + input box present, no bubbles in the dump).
    Dragging down (y2 > y1, _collect's gesture for finding our own line) = drags the bottom sheet away and reveals the chat (our line is already off screen)."""

    def __init__(self, xml=SHEET_1207):
        super().__init__(history=[("muse", ["Sure, updating the price now."])])
        self.xml, self.dragged = xml, False

    def swipe(self, x1, y1, x2, y2):
        self.swipes += 1
        self.dragged = self.dragged or y2 > y1

    def dump(self):
        return super().dump() if self.dragged else self.xml


def test_peek_sheet_covering_chat_returns_approval_without_swiping():
    # Red if: the approval sheet covers the chat -> peek goes into _collect, drags down for our own line and drags the sheet away -> status=done,
    # approvals=[], publish sends no "waiting for your approval" card; or the first screen isn't recognized as a sheet (the "允许" text node isn't clickable)
    ph = SheetPhone()
    r = M.peek(PUB, Ctx(ph))
    assert r["status"] == "approval" and r["approvals"] == ["允许", "拒绝"], r
    assert not r["found"] and r["reply"] == "" and ph.swipes == 0 and not ph.dragged
    assert ph.events[-1] == "done" and r["screen_off"]


def test_approval_marker_alone_counts_as_approval():
    # Red if: the sheet is long, "允许 / 拒绝" are scrolled out / not rendered and only the bottom "需要批准" bar is left -> approvals=[] read as not waiting,
    # peek swipes the screen; or a Muse reply bubble that happens to be just "需要批准" is also taken as a sheet
    no_btn = SHEET_1207.replace('text="允许"', 'text=""').replace('text="拒绝"', 'text=""')
    assert M.parse(no_btn).approvals == ["需要批准"]
    assert M.parse(SHEET_1207).approvals == ["允许", "拒绝"]      # button present: record only the button, no extra marker
    r = M.peek(PUB, Ctx(SheetPhone(no_btn)))
    assert r["status"] == "approval" and r["approvals"] == ["需要批准"]
    bubble = ("<?xml version='1.0'?><hierarchy>" + _node("hatch-chat-view", kids=_node(
        "hatch-message-assistant", kids=_node(text="需要批准", cls="android.widget.TextView"))) + "</hierarchy>")
    assert M.parse(bubble).approvals == []
    foreign = bubble.replace('<node text="需要批准"', '<node package="com.android.systemui" text="需要批准"')
    foreign = foreign.replace("hatch-message-assistant", "")          # outside a bubble, but text from the system notification shade
    assert M.parse(foreign).approvals == []
    assert M.parse(no_btn.replace('resource-id="hatch-chat-view"', 'resource-id=""')).approvals == []   # not on the chat page


def test_peek_foreign_allow_dialog_is_not_muse_approval():
    # Red if: "允许 / 拒绝" of a system permission box / another app on top is taken as a Muse sheet -> peek returns approval,
    # publish spends its only auto-allow; it should still count as not on the chat page (BeforeEffectError, look again next round)
    btns = "".join(_node(clickable="true", bounds=f"[60,{y}][1020,{y + 100}]",
                         kids=_node(text=t, cls="android.widget.TextView")) for t, y in (("允许", 1200), ("拒绝", 1350)))
    xml = "<?xml version='1.0'?><hierarchy>" + btns.replace("<node ", '<node package="com.android.permissioncontroller" ') \
        + "</hierarchy>"
    assert M.parse(xml).approvals == []
    with pytest.raises(BeforeEffectError):
        M.peek(PUB, Ctx(SheetPhone(xml)))
    with pytest.raises(BeforeEffectError):       # buttons but not on the Muse chat page: still counts as not on the chat page
        M.peek(PUB, Ctx(SheetPhone(SHEET_1207.replace('resource-id="hatch-chat-view"', 'resource-id=""'))))


def test_peek_respects_checkin_window():
    # Fails if: the phone is woken during check-in windows
    ph = FakePhone(history=[("user", [PUB])])
    with pytest.raises(BeforeEffectError):
        M.peek(PUB, Ctx(ph, busy="打卡"))
    assert not ph.events


def test_reply_without_own_sentence_on_screen_is_unmatched(monkeypatch):
    # Fails if: our message isn't found after scrolling everywhere but done is still recorded with other paragraphs as its reply
    ph = FakePhone(["stream", ("reply", ["x"]), ("reply", ["x"])])
    monkeypatch.setattr(M, "_collect", lambda phone, text, sleep: (["old link"], True, [], False))
    r = M.chat({"text": "hello there"}, Ctx(ph))
    assert r["reply_status"] == "unmatched"


def test_reply_stops_at_next_user_message():
    # Fails if: Muse replies after another user message following ours are included (peek for item 1 gets item 2's link)
    s = M.Screen(chat=True, msgs=[M.Msg("user", ["first"]), M.Msg("muse", ["reply 1"]), M.Msg("user", ["second"]),
                                  M.Msg("muse", ["reply 2"])])
    assert M.reply_after(s, "first") == (True, ["reply 1"])
    assert M.reply_after(M.Screen(chat=True, msgs=s.msgs[1:]), "first") == (False, ["reply 1"])


def test_approval_without_own_sentence_on_screen_is_not_attributed(monkeypatch):
    # Fails if: while waiting for approval with our message off screen, old paragraphs on screen are taken as the reply
    ph = FakePhone(["approval"], history=[("muse", ["LINK: old"])])
    monkeypatch.setattr(M, "reply_after", lambda s, t: (False, ["LINK: old"]))   # our message scrolled off; old paragraphs on screen
    r = M.chat({"text": "please publish"}, Ctx(ph))
    assert r["reply_status"] == "approval" and "old" not in r["reply"]


# ---------- AdbPhone.dump: a failed dump counts as unreadable; never cat the old file ----------
class StaleDevice:
    """Fake adb shell: stores /sdcard files by path; a failed uiautomator dump writes no file (as on the device: the old file remains)."""

    def __init__(self, ui, fail):
        self.files, self.ui, self.fail, self.n, self.cmds, self.lie, self.ro = {}, ui, fail, 0, [], False, False

    def run(self, argv, input=None, timeout=60):
        cmd = argv[-1] if argv[-2] == "shell" else ""
        self.cmds.append(cmd)
        out = ""
        for part in (p.strip() for p in cmd.replace("&&", ";;").split(";")):
            if not part:                             # "&&": stop if the previous part failed
                if out.startswith("rm: "):
                    break
                continue
            if part.startswith("rm -f "):
                if self.ro:                          # read-only storage: can't delete; the old file remains
                    out += f"rm: {part[6:]}: Read-only file system\n"
                    continue
                self.files.pop(part[6:], None)
            elif part.startswith("uiautomator dump"):
                path = part.split()[-1] if len(part.split()) > 2 else "/sdcard/window_dump.xml"
                self.n += 1
                if self.fail(self.n):
                    out += "ERROR: could not get idle state.\n"
                else:
                    if not self.lie:
                        self.files[path] = self.ui()
                    out += f"UI hierchary dumped to: {path}\n"
            elif part.startswith("cat "):
                if part[4:] not in self.files:
                    return 1, "", f"cat: {part[4:]}: No such file or directory"
                out += self.files[part[4:]]
        return 0, out, ""


def _adbphone(dev, monkeypatch):
    monkeypatch.setenv("SLEEP_SCALE", "0")

    class C:
        pass
    c = C()
    c.run = dev.run
    return M.AdbPhone(c)


def test_adbphone_failed_dump_is_unreadable_not_stale_file(monkeypatch):
    # Fails if: a failed dump still cats the previous file (as Adb.dump_ui does) -> stale snapshot
    dev = StaleDevice(lambda: "<hierarchy>v1</hierarchy>", lambda n: n >= 2)
    ph = _adbphone(dev, monkeypatch)
    assert "v1" in ph.dump()
    assert ph.dump() == "" and ph.dump() == ""


def test_adbphone_dump_claims_success_but_file_missing_is_unreadable(monkeypatch):
    # Fails if: only the "dumped to" marker is trusted without deleting the old file first -> stale snapshot; or cat's error text is taken as UI (the device reports success even when the write fails)
    dev = StaleDevice(lambda: "<hierarchy>v1</hierarchy>", lambda n: False)
    ph = _adbphone(dev, monkeypatch)
    assert "v1" in ph.dump()
    dev.lie = True                               # reports "dumped to" but wrote no file
    assert ph.dump() == ""


def test_adbphone_cannot_delete_old_file_is_unreadable(monkeypatch):
    # Fails if: dump continues after rm fails (read-only storage) and uiautomator falsely reports success -> stale snapshot
    dev = StaleDevice(lambda: "<hierarchy>v1</hierarchy>", lambda n: False)
    ph = _adbphone(dev, monkeypatch)
    assert "v1" in ph.dump()
    dev.ro, dev.lie = True, True
    assert ph.dump() == ""


def test_stale_snapshots_during_reply_are_not_done(monkeypatch):
    # Fails if: dumps fail repeatedly mid-reply and the same stale snapshot read twice is judged "finished" -> only half the reply archived
    fake = FakePhone(["stream", ("reply", ["part"]), ("reply", ["part", "rest"])])
    after = [0]

    def fail(n):
        if fake.sent:
            after[0] += 1
        return 3 <= after[0] <= 8
    dev = StaleDevice(lambda: FakePhone.dump(fake), fail)
    adb = _adbphone(dev, monkeypatch)
    fake.dump = adb.dump
    out = M.chat({"text": "hello"}, Ctx(fake))
    assert out["reply_status"] == "done" and out["reply"] == "part\nrest"


# ---------- _collect stitches down to the next user message ----------
PUB_B = "Hi Muse, please publish it (ref idle-9f8e7d6c)"


@pytest.mark.parametrize("window", [3, 4, 5])
def test_peek_interleaved_items_stops_at_next_user_message(window):
    # Fails if: scrolling past the next user message until it leaves the top stitches another item's reply (incl. item B's listing link) into A's
    ph = FakePhone(history=[("user", [PUB]), ("muse", ["A para 1", "A para 2", "A para 3"]), ("user", [PUB_B]),
                            ("muse", ["B para 1", "LINK: https://www.facebook.com/marketplace/item/222/",
                                      "TITLE: Chair", "PRICE: 30", "B tail"])], window=window)
    r = M.peek(PUB, Ctx(ph))
    assert r["found"] and r["reply"].split("\n") == ["A para 1", "A para 2", "A para 3"]
    assert "item/222" not in r["reply"] and not r["truncated"]


def test_collect_stops_when_own_and_next_user_share_first_screen():
    # Fails if: scrolling continues although our message and the next user message share the screen -> both leave the top and another item's paragraphs get stitched
    ph = FakePhone(history=[("user", [PUB]), ("muse", ["A only"]), ("user", [PUB_B]),
                            ("muse", [f"B {i}" for i in range(8)])], window=3)
    ph.top = 0
    paras, truncated, _, found = M._collect(ph, PUB, lambda s: None)
    assert found and paras == ["A only"] and not truncated and ph.swipes == 0


def test_next_user_shown_counts_user_message_at_screen_top():
    # Fails if: with ours off the top and the next user message exactly at the top, it isn't recognized (one more scroll stitches another item's reply)
    s = M.Screen(chat=True, msgs=[M.Msg("user", [PUB_B]), M.Msg("muse", ["B para"])])
    assert M.next_user_shown(s, PUB)
    assert not M.next_user_shown(M.Screen(chat=True, msgs=[M.Msg("muse", ["A para"])]), PUB)
    assert not M.next_user_shown(M.Screen(chat=True, msgs=[M.Msg("user", [PUB]), M.Msg("muse", ["A"])]), PUB)


def test_peek_stops_at_next_user_message_with_identical_text():
    # Fails if: a next user message identical to ours (scheduled prompt) is taken as ours, and scrolling stitches the later reply / link
    ph = FakePhone(history=[("user", [PUB]), ("muse", ["A para 1", "A para 2", "A para 3"]), ("user", [PUB]),
                            ("muse", ["B para 1", "LINK: https://www.facebook.com/marketplace/item/222/", "B tail"])],
                   window=3)
    ph.top = 0                                         # viewport rests on the earlier message (app reopened mid-history)
    paras, truncated, _, found = M._collect(ph, PUB, lambda s: None)
    assert found and paras == ["A para 1", "A para 2", "A para 3"] and not truncated


def test_scrolled_down_splits_carried_and_new_users():
    # Fails if: a same-text new user message is taken as ours (position / previous paragraphs not compared), doubt not reported when undecidable, or the wrong paragraph start is used
    def scr(*ms):
        return M.Screen(chat=True, msgs=list(ms))
    prev = scr(M.Msg("user", ["x"], y=100), M.Msg("user", ["mine"], y=500), M.Msg("muse", ["r1"], y=600))
    moved = scr(M.Msg("user", ["mine"], y=200), M.Msg("muse", ["r1", "r2"], y=300))
    assert M.scrolled_down(prev, moved) == ([M.Msg("muse", ["r1", "r2"])], False, "carried")
    new_below = scr(M.Msg("muse", ["r2"], y=300), M.Msg("user", ["mine"], y=700), M.Msg("muse", ["s1"], y=800))
    assert M.scrolled_down(prev, new_below) == ([M.Msg("muse", ["r2"])], True, "gone")      # y grew = newly arrived
    new_above = scr(M.Msg("muse", ["r2"], y=100), M.Msg("user", ["mine"], y=400), M.Msg("muse", ["s1"], y=500))
    assert M.scrolled_down(prev, new_above) == ([M.Msg("muse", ["r2"])], True, "gone")      # following paragraphs don't match = newly arrived
    assert M.scrolled_down(prev, scr(M.Msg("muse", ["r3"], y=300))) == ([M.Msg("muse", ["r3"])], False, "gone")
    same_reply = scr(M.Msg("muse", ["r1"], y=100), M.Msg("user", ["mine"], y=700), M.Msg("muse", ["r1"], y=800))
    assert M.scrolled_down(prev, same_reply)[1:] == (True, "gone")     # same-text reply start also recognized: moved down = newly arrived
    bare = scr(M.Msg("user", ["mine"], y=900))                                               # nothing after it on the previous screen
    assert M.scrolled_down(bare, scr(M.Msg("user", ["mine"], y=400), M.Msg("muse", ["s1"], y=500)))[2] == "doubt"


def test_collect_marks_gap_when_next_user_tops_screen_after_scroll(monkeypatch):
    # Fails if: after scrolling one screen the next user message is right at the top (paragraphs may have been missed) yet it's reported complete
    s0 = M.Screen(chat=True, msgs=[M.Msg("user", [PUB], y=400), M.Msg("muse", ["A1"], y=500)], sig=(1,))
    s1 = M.Screen(chat=True, msgs=[M.Msg("user", [PUB_B], y=300), M.Msg("muse", ["B1"], y=400)], sig=(2,))
    screens = iter([s0, s1])

    class P:
        def swipe(self, *a):
            pass
    monkeypatch.setattr(M, "_screen", lambda phone, sleep, tries=3: next(screens))
    paras, truncated, _, found = M._collect(P(), PUB, lambda s: None)
    assert found and paras == ["A1"] and truncated


def test_collect_stops_on_doubt_without_stitching(monkeypatch):
    # Fails if: nothing after ours on the previous screen to compare and the same-text one here is followed by a link -> stitched / reported complete although undecidable
    s0 = M.Screen(chat=True, msgs=[M.Msg("user", [PUB], y=900)], sig=(1,))
    s1 = M.Screen(chat=True, msgs=[M.Msg("user", [PUB], y=300), M.Msg("muse", ["LINK: other"], y=400)], sig=(2,))
    screens = iter([s0, s1])

    class P:
        def swipe(self, *a):
            pass
    monkeypatch.setattr(M, "_screen", lambda phone, sleep, tries=3: next(screens))
    paras, truncated, _, found = M._collect(P(), PUB, lambda s: None)
    assert found and paras == [] and truncated


def test_collect_marks_gap_when_reply_start_skipped(monkeypatch):
    # Fails if: ours at the bottom with the reply not visible, one swipe skips the reply start (ours off screen, second half visible) yet it's reported complete
    s0 = M.Screen(chat=True, msgs=[M.Msg("muse", ["old"], y=300), M.Msg("user", [PUB], y=900)], sig=(1,))
    s1 = M.Screen(chat=True, msgs=[M.Msg("muse", ["A3", "A4"], y=300)], sig=(2,))
    s2 = M.Screen(chat=True, msgs=[M.Msg("muse", ["A3", "A4"], y=300)], sig=(2,))
    screens = iter([s0, s1, s2])

    class P:
        def swipe(self, *a):
            pass
    monkeypatch.setattr(M, "_screen", lambda phone, sleep, tries=3: next(screens))
    paras, truncated, _, found = M._collect(P(), PUB, lambda s: None)
    assert found and truncated


def test_phone_busy_is_typed_and_probe_reports_lock(tmp_path, monkeypatch):
    # Fails if: check-in windows / held device.lock don't raise PhoneBusy (idle publishing would count it as a failure and go manual after a few rounds);
    # phone_busy doesn't release the probed lock / doesn't recognize a held lock
    ph = FakePhone()
    with pytest.raises(M.PhoneBusy) as ei:
        M.chat({"text": "hi"}, Ctx(ph, busy="wukong 打卡阶段 1 时段"))
    assert M.is_busy_msg(str(ei.value)) and not M.is_busy_msg("输入框读回对不上")   # recognizable from the message alone after the executor
    lock = tmp_path / "device.lock"
    real = M.DeviceLock
    monkeypatch.setattr(M, "DeviceLock", lambda: real(lock))
    monkeypatch.setattr(M, "checkin_busy", lambda now: "")
    noon = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
    assert M.phone_busy(noon) == "" and M.phone_busy(noon) == ""        # released after probing: two probes in a row both empty
    with M.DeviceLock():
        with pytest.raises(M.PhoneBusy):
            with M.DeviceLock():
                pass
        assert "device.lock" in M.phone_busy(noon)
    monkeypatch.setattr(M, "checkin_busy", lambda now: "豌豆打卡阶段 1 时段")
    assert "不动手机" in M.phone_busy(noon)


# ---------- sending photos to Muse: system photo picker ----------
# On the device: the menu from "+" (content-desc 添加附件) isn't in the dump; "照片" -> Android 15 PhotoPicker, cells have
# content-desc "拍摄于 2026年12月4日 上午10:58:37的照片" (taken at …), sorted new -> old; selected cells have selected=true, with "添加(N 项)" (Add (N)) at the bottom;
# after adding, each image gets a "移除附件" (remove attachment) above the input box; each image in a sent user bubble has content-desc "图片".
ALBUM = "Gideon-idle-0a1b2c3d"
PK = "com.android.providers.media.module:id/"
OFFSET = -8 * 3600                       # the fake phone's local zone (PST); cell labels and `date -d` both use it


def _local(ts):
    return datetime.fromtimestamp(ts + OFFSET, timezone.utc).replace(tzinfo=None)


def _label(ts, t=None):
    t = t or _local(ts)
    half, h = ("上午" if t.hour < 12 else "下午"), (t.hour % 12 or 12)
    return f"拍摄于 {t.year}年{t.month}月{t.day}日 {half}{h}:{t.minute:02d}:{t.second:02d}的照片"


def _grid(n):
    """Bubbles with images (real device): 1 image is described "图片"; several form a 2×2 grid, visible cells "图片，i/N", above 4 the 4th cell is "另外K张图片"."""
    if n == 1:
        return _node(desc="图片")
    if n <= 4:
        return "".join(_node(desc=f"图片，{i + 1}/{n}") for i in range(n))
    return "".join(_node(desc=f"图片，{i + 1}/{n}") for i in range(3)) + _node(desc=f"另外{n - 4}张图片") + _node(text="")


class PhotoPhone(FakePhone):
    """FakePhone + attachment button / "+" menu / system photo picker / attachment previews / bubbles with images. album: {filename: timestamp}; others: other images' timestamps.
    drop_on_add: how many the app drops after tapping "Add"; bubble_images: how many the sent bubble shows (None = as many as sent); wall: {timestamp: local time}
    override (wall clock repeats when DST falls back); lag: dumps until the new bubble appears after sending (generating meanwhile); hide_images: images in the bubble need a swipe to appear;
    chip_at_menu: the "照片" menu item's spot covers something tappable on the chat page (chip_scrolls: one swipe of the chat scrolls it away); blind_after_add: UI
    unreadable after tapping "Add". eat_drags: how many first slow drags have no effect; fling: extra pixels each slow drag slides (inertia).
    Attachment strip per real device geometry (MI 6): horizontal scroll, cell pitch 288, thumbnail width 264, viewport 48..1032, off-screen cells not in the dump,
    a half-scrolled cell has its tappable box narrowed. Picker per real device: a big backward swipe past the top drags the bottom sheet away."""
    ATTACH = (117, 795)
    MENU_PHOTOS = (54 + P.MENU_PHOTOS_DX, 723 + P.MENU_PHOTOS_DY)

    def __init__(self, frames=(), *, album=None, others=(), picker=False, preselected=(), attachments=0,
                 drop_on_add=0, bubble_images=None, double_select=False, wall=None, lag=0, hide_images=False,
                 chip_at_menu=False, blind_after_add=False, cloud="null", approval_on=None, chip_scrolls=False,
                 eat_drags=0, fling=0, extra_on_add=0, drop_on_type=0, rewind_on_type=False,
                 add_on_type=0, drag_error_at=0, **kw):
        super().__init__(frames, **kw)
        self.album, self.others = dict(album or {}), list(others)
        self.photos = sorted([*self.album.values(), *others], reverse=True)   # picker "Recent": new -> old
        self.menu, self.picker, self.row = False, picker, 0
        self.selected = list(preselected)
        self.attached = [None] * attachments
        self.drop_on_add, self.bubble_images, self.images = drop_on_add, bubble_images, {}
        self.cancelled, self.taps, self.double = 0, [], double_select
        self.wall, self.lag, self.pending, self.hide_after, self.hiding = dict(wall or {}), lag, None, hide_images, False
        self.chip_at_menu, self.blind_after_add, self.blind = chip_at_menu, blind_after_add, False
        self.chip_scrolls, self.scrolled_chat = chip_scrolls, False
        self.scroll, self.eat_drags, self.fling, self.drags = 0, eat_drags, fling, 0
        self.extra_on_add, self.drop_on_type, self.rewind_on_type = extra_on_add, drop_on_type, rewind_on_type
        self.add_on_type, self.drag_error_at = add_on_type, drag_error_at
        self.cloud, self.approval_on = cloud, approval_on      # approval_on: "query" (while querying the media store) / "menu" (when opening the menu) Muse shows Allow

    def _wall(self, ts):
        return self.wall.get(ts) or _local(ts)

    # ---- phone shell ----
    def shell(self, cmd):
        d = f"{P.ALBUM_ROOT}/{ALBUM}"
        if cmd.startswith("ls -1 "):
            if cmd != f"ls -1 {d}" or not self.album:
                return f"ls: {cmd[6:]}: No such file or directory"
            return "\n".join(sorted(self.album))
        if cmd.startswith("dumpsys activity provider"):
            return "" if self.cloud is None else f"  Cloud provider:\n        mCloudProvider={self.cloud}\n"
        if cmd.startswith("content query"):
            if self.approval_on == "query":
                self.approval = True
            rows = [f"Row: {i} _id={1000 + i}, _data={d}/{n}, datetaken=NULL, date_modified={t}"
                    for i, (n, t) in enumerate(sorted(self.album.items()))]
            rows += [f"Row: {50 + i} _id={2000 + i}, _data=/storage/emulated/0/DCIM/Camera/x{i}.jpg, "
                     f"datetaken={t * 1000}, date_modified=1" for i, t in enumerate(self.others)]
            return "\n".join(rows)
        if cmd.startswith("date -d"):
            return "\n".join(f"{self._wall(int(t)):%Y-%m-%d %H:%M:%S}" for t in re.findall(r"@(\d+)", cmd))
        return super().shell(cmd)

    # ---- tap / swipe ----
    def tap(self, x, y):
        self.taps.append((x, y))
        if self.picker:
            if (x, y) == (84, 409):                                  # Cancel
                self.picker, self.selected = False, []
                self.cancelled += 1
            elif (x, y) == (884, 1787) and self.selected:              # Add (N)
                self.attached = list(self.selected)[: max(0, len(self.selected) - self.drop_on_add)]
                self.attached += [None] * self.extra_on_add
                self.picker, self.selected, self.blind, self.scroll = False, [], self.blind_after_add, 0
            else:
                for ts, box in self._tiles():
                    x1, y1, x2, y2 = box
                    if x1 <= x <= x2 and y1 <= y <= y2:
                        self.selected.remove(ts) if ts in self.selected else self.selected.append(ts)
                        nxt = [t for t in self.photos if t < ts and t not in self.selected]
                        if self.double and nxt:            # one tap hits two cells (app / finger jitter)
                            self.selected.append(nxt[0])
            return
        if self.menu:
            self.menu = False
            if (x, y) == self.MENU_PHOTOS:
                self.picker, self.row = True, 0
            return
        if (x, y) == self.ATTACH:
            self.menu = not self.menu
            if self.approval_on == "menu":
                self.approval = True
            return
        for i, box, _ in self._strip():
            if (x, y) == ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2):
                self.attached.pop(i)
                return
        if (x, y) == (960, 1065) and (self.input or self.attached):
            self.images[len(self.msgs)] = len(self.attached) if self.bubble_images is None else self.bubble_images
            self.attached, self.hiding = [], self.hide_after
            super().tap(x, y)
            if self.lag:                                         # the new bubble appears a few dumps later; generation starts first
                self.pending, self.streaming = self.msgs.pop(), True
            return
        super().tap(x, y)

    def swipe(self, x1, y1, x2, y2):
        if not self.picker and y1 == y2 and self.attached:       # fast swipe on the attachment strip: high inertia, swiping right goes straight back to the far left
            self.scroll = 0 if x2 > x1 else self._max_scroll()
            return
        if not self.picker:
            if y1 >= 450:                                        # can't swipe starting on the avatar, nothing gets revealed
                self.hiding, self.scrolled_chat = False, True
            return super().swipe(x1, y1, x2, y2)
        if y2 - y1 > 500 and self.row < 3:                       # swiped past the top: the whole bottom sheet is dragged away (seen on the device)
            self.picker, self.selected = False, []
            return
        rows = (len(self.photos) + 2) // 3
        self.row = max(0, min(rows - 1, self.row + (2 if y2 < y1 else -2)))

    def type(self, chunk):
        super().type(chunk)
        for _ in range(self.drop_on_type):                       # a few dropped while typing
            self.attached.pop()
        self.drop_on_type = 0
        self.attached += [None] * self.add_on_type
        self.add_on_type = 0
        if self.rewind_on_type:                                  # the strip resets to the far left once the keyboard pops up
            self.scroll = 0

    def drag(self, x1, y1, x2, y2, ms):
        if self.picker:                                          # a short slow drag = scroll one row
            assert 0 < y2 - y1 <= 400
            self.row = max(0, self.row - 1)
            return
        assert self.attached and y1 == y2 and 431 < y1 < 719      # horizontal drags on the strip only
        self.drags += 1
        if self.drags == self.drag_error_at:
            raise RuntimeError("incoming call")
        if self.eat_drags:
            self.eat_drags -= 1
            return
        moved = abs(x1 - x2) - 20 + self.fling                   # same both ways: the touch slop eats a bit
        self.scroll = max(0, min(self._max_scroll(), self.scroll + (moved if x1 > x2 else -moved)))

    def _max_scroll(self):
        return max(0, len(self.attached) * 288 + 24 - 984)

    def _strip(self):
        """Attachments visible on screen -> [(index, tappable box, remove button box)]."""
        self.scroll = min(self.scroll, self._max_scroll())
        out = []
        for i in range(len(self.attached)):
            left = 72 + 288 * i - self.scroll
            if left + 252 <= 48 or left + 180 >= 1032:
                continue
            box = (max(left + 144, 24), 431, left + 264 if left < 48 else min(left + 288, 1032), 575)
            out.append((i, box, (max(left + 180, 48), 467, min(left + 252, 1032), 539)))
        return out

    def _tiles(self):
        out = []
        for i, ts in enumerate(self.photos):
            r = i // 3 - self.row
            y1 = 673 + 363 * r
            if r >= 0 and y1 < 1920:
                out.append((ts, (363 * (i % 3), y1, 363 * (i % 3) + 354, min(1920, y1 + 354))))
        return out

    # ---- dump ----
    def dump(self):
        if self.picker:
            tiles = "".join(_node(desc=_label(ts, self._wall(ts)), cls="android.widget.FrameLayout", clickable="true",
                                  bounds="[%d,%d][%d,%d]" % box, kids=_node(f"{PK}icon_thumbnail"))
                            .replace('clickable="true"', f'clickable="true" selected="{str(ts in self.selected).lower()}"', 1)
                            for ts, box in self._tiles())
            bar = (_node(f"{PK}picker_bottom_bar", bounds="[0,1704][1080,1920]", clickable="true",
                         kids=_node(f"{PK}button_add", f"添加（{len(self.selected)} 项）", "android.widget.Button",
                                    "[736,1709][1032,1866]", "true")) if self.selected else "")
            body = (_node(f"{PK}bottom_sheet", kids=_node(f"{PK}picker_tab_recyclerview", bounds="[0,505][1080,1920]",
                                                         kids=tiles)
                          + _node(desc="取消", cls="android.widget.ImageButton", bounds="[0,325][168,493]",
                                  clickable="true")
                          + _node(desc="照片", bounds="[228,337][540,481]").replace('content-desc', 'selected="true" content-desc')
                          + bar))
            return "<?xml version='1.0'?><hierarchy>" + body + "</hierarchy>"
        if self.blind:
            return ""
        if self.pending is not None:
            if self.lag:
                self.lag -= 1
            else:
                self.msgs.append(self.pending)
                self.pending = None
        xml = super().dump()
        if self.login:
            return xml
        extra = _node(desc="添加附件", cls="android.widget.Button", bounds="[54,723][180,867]", clickable="true")
        if self.chip_at_menu and not (self.chip_scrolls and self.scrolled_chat):
            extra += _node(text="Yes, run the check", clickable="true", bounds="[200,300][420,420]")
        for i in range(len(self.attached)):                    # thumbnails: a half-visible cell is in the dump too
            left = 72 + 288 * i - self.scroll
            if left + 264 > 48 and left < 1032:
                extra += _node(desc="查看图片", bounds=f"[{max(left, 48)},431][{min(left + 264, 1032)},700]")
        for _, box, button in self._strip():
            extra += _node(clickable="true", bounds="[%d,%d][%d,%d]" % box,
                           kids=_node(desc="移除附件", bounds="[%d,%d][%d,%d]" % button))
        xml = re.sub(r'(<node text="[^"]*" resource-id="hatch-message-input")', lambda m: extra + m.group(1), xml, count=1)
        flat, top = self._flat(), self._top()                  # user bubble with images: image nodes hang under that message node (matched by on-screen order)
        idxs = list(dict.fromkeys(i for i, _ in flat[top:top + self.window]))
        out, k = [], 0
        for part in re.split(r'(<node text="" resource-id="hatch-message-(?:user|assistant)"[^>]*>)', xml):
            out.append(part)
            if part.startswith('<node text="" resource-id="hatch-message-'):
                n = self.images.get(idxs[k], 0) if k < len(idxs) else 0
                k += 1
                if n and not self.hiding:
                    out.append(_grid(n))
        return "".join(out)


T0 = 1796410717                           # date_modified of 01.jpg as measured on device (PST 12-04 10:58:37)


def _album(n=2, step=-60):
    return {f"{i + 1:02d}.jpg": T0 + step * i for i in range(n)}


def test_label_time_reads_real_picker_labels():
    # Fails if: AM / PM / 12 o'clock conversion is wrong, or the English UI isn't recognized -> picker cells unrecognized, no image selectable
    assert P.label_time("拍摄于 2026年12月4日 上午10:58:37的照片") == datetime(2026, 12, 4, 10, 58, 37)
    assert P.label_time("拍摄于 2026年11月26日 下午11:50:56的照片") == datetime(2026, 11, 26, 23, 50, 56)
    assert P.label_time("拍摄于 2026年1月2日 上午12:05:00的照片") == datetime(2026, 1, 2, 0, 5)
    assert P.label_time("Photo taken on Dec 4, 2026, 10:58:37 PM") == datetime(2026, 12, 4, 22, 58, 37)
    assert P.label_time("拍摄于 2026年12月4日 上午10:58的照片") is None          # no seconds: never guess by the minute


def test_media_rows_and_phone_local_use_phone_clock():
    # Fails if: conversion uses the server's zoneinfo (its tz database put local December at -07:00, one hour off) / NULL not recognized as None
    rows = P.media_rows("Row: 0 _id=1000000083, _data=/storage/emulated/0/Pictures/Gideon-idle-941539d0/01.jpg, "
                        "datetaken=NULL, date_modified=1796410717")
    assert rows == [{"_id": "1000000083", "_data": "/storage/emulated/0/Pictures/Gideon-idle-941539d0/01.jpg",
                     "datetaken": None, "date_modified": "1796410717"}]
    assert P._stamp(rows[0]) == T0 and P._stamp({"datetaken": "1796410717999", "date_modified": "1"}) == T0
    ph = PhotoPhone()
    assert P.phone_local(ph, [T0]) == [datetime(2026, 12, 4, 10, 58, 37)]


def test_album_photos_attached_in_name_order_sent_and_read_back():
    # Fails if: not tapped in filename order / "Add (N)" and attachment count not read back / images in the sent bubble not counted / verify doesn't check image count
    alb = {"01.jpg": T0 - 600, "02.jpg": T0}                  # 02 is newer, so it sorts before 01 in the picker
    ph = PhotoPhone([("reply", ["RECEIVED 2"])], album=alb, others=[T0 + 3600 * k for k in range(1, 20)])
    ctx = Ctx(ph)
    r = M.chat({"text": "Here are 2 photos", "album": ALBUM, "photos": 2}, ctx)
    assert ph.sent == ["Here are 2 photos"] and ph.images == {0: 2}
    assert r["photos_sent"] == 2 and r["photos_seen"] == 2 and r["album"] == ALBUM and r["reply"] == "RECEIVED 2"
    assert ph.cancelled == 0 and not ph.attached and not ph.picker
    assert M.verify({"album": ALBUM, "photos": 2}, r, ctx)[0]
    assert ctx.muse_archive.rows[0]["meta"] == {"album": ALBUM, "photos": 2}


def test_album_selection_follows_file_name_order():
    # Fails if: tapped by picker position (new -> old) instead of filename -> Muse's first image isn't the cover
    alb = {"01.jpg": T0 - 600, "02.jpg": T0, "03.jpg": T0 - 1200}
    ph = PhotoPhone([("reply", ["ok"])], album=alb)
    seq = []
    orig = ph.tap

    def tap(x, y):
        before = list(ph.selected)
        orig(x, y)
        if ph.picker and len(ph.selected) > len(before):
            seq.append(ph.selected[-1])
    ph.tap = tap
    M.chat({"text": "three photos", "album": ALBUM, "photos": 3}, Ctx(ph))
    assert seq == [alb["01.jpg"], alb["02.jpg"], alb["03.jpg"]] and ph.images == {0: 3}


def test_album_photo_below_the_fold_scrolls_to_it():
    # Fails if: only the first screen is searched, so targets further down aren't found (album image times are the originals' times, maybe older than dozens of others)
    ph = PhotoPhone([("reply", ["ok"])], album={"01.jpg": T0}, others=[T0 + 60 * k for k in range(1, 40)])
    r = M.chat({"text": "old photo", "album": ALBUM}, Ctx(ph))
    assert r["photos_seen"] == 1 and ph.row > 0


def test_photo_same_second_as_another_is_not_sent_and_picker_never_opened():
    # Fails if: two images with the same second are tapped anyway -> one of the owner's other photos might be sent to Muse
    ph = PhotoPhone(album={"01.jpg": T0}, others=[T0])
    with pytest.raises(BeforeEffectError, match="同一秒"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and not ph.picker and PhotoPhone.ATTACH not in ph.taps


@pytest.mark.parametrize("params,why", [({"album": "DCIM"}, "Gideon-"), ({"album": "Gideon-x/../../DCIM"}, "Gideon-"),
                                        ({"photos": 2}, "album"), ({"album": ALBUM, "photos": 11}, "1–10")])
def test_album_params_rejected_before_touching_phone(params, why):
    # Fails if: album not restricted to Gideon-<id> (could be used to send the owner's private album) / photos not checked
    ph = PhotoPhone(album=_album())
    with pytest.raises(BeforeEffectError, match=why):
        M.chat({"text": "x", **params}, Ctx(ph))
    assert ph.events == [] and ph.sent == []


def test_album_count_mismatch_is_not_sent():
    # Fails if: sending although the album count differs from what should be sent (incomplete push / old images left)
    ph = PhotoPhone(album=_album(2))
    with pytest.raises(BeforeEffectError, match="不是要发的 3 张"):
        M.chat({"text": "x", "album": ALBUM, "photos": 3}, Ctx(ph))
    assert ph.sent == [] and not ph.picker


def test_stale_picker_on_open_is_cancelled_then_plain_chat_sends_text_only():
    # Fails if: a leftover picker covering the chat page is judged "won't open" and the owner notified, or the previous selection is sent too (the picker lives in the app's task stack)
    ph = PhotoPhone([("reply", ["ok"])], album=_album(), picker=True, preselected=[T0])
    ctx = Ctx(ph)
    r = M.chat({"text": "hello"}, ctx)
    assert ph.cancelled == 1 and ph.sent == ["hello"] and ph.images == {0: 0} and r["reply"] == "ok"
    assert not ctx.pushed and "photos_sent" not in r


def test_leftover_attachment_blocks_chat_and_is_left_alone():
    # Fails if: unsent attachments above the input box are sent anyway -> that image goes to Muse with this message; or deleted for someone
    ph = PhotoPhone([("reply", ["ok"])], attachments=1)
    with pytest.raises(BeforeEffectError, match="1 个没发出的附件"):
        M.chat({"text": "hello"}, Ctx(ph))
    assert ph.sent == [] and len(ph.attached) == 1 and not ph.focused      # stops without tapping the input box or typing


def test_stray_extra_selection_in_picker_is_caught_by_add_count():
    # Fails if: only the tapped cell's selected is checked, not "Add (N)" -> a mis-tap / extra app selection (maybe a private photo) gets attached
    ph = PhotoPhone(album={"01.jpg": T0}, others=[T0 - 60, T0 - 120], double_select=True)
    with pytest.raises(BeforeEffectError, match="没读回选中"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and not ph.picker and ph.cancelled == 1 and ph.attached == []


def test_attachments_not_read_back_are_removed_and_nothing_sent():
    # Fails if: sending although an attachment went missing after "Add"; or after failure attachments stay in the input box and go out with the next message
    ph = PhotoPhone([("reply", ["ok"])], album=_album(2), drop_on_add=1)
    with pytest.raises(BeforeEffectError, match="附件"):
        M.chat({"text": "x", "album": ALBUM, "photos": 2}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


def test_input_readback_mismatch_with_photos_removes_attachments():
    # Fails if: when text wasn't fully typed only the text is cleared, not the images -> images remain and go out with the next muse.chat
    ph = PhotoPhone([("reply", ["ok"])], album=_album(1), max_input=5)
    with pytest.raises(BeforeEffectError, match="读回对不上"):
        M.chat({"text": "longer than five", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == [] and ph.input == ""


def test_photo_missing_in_picker_cancels_picker():
    # Fails if: the picker isn't closed when the image isn't found -> next app launch lands on the picker
    ph = PhotoPhone(album={"01.jpg": T0}, others=[T0 + 60, T0 - 60])
    ph.photos.remove(T0)                                        # in the media store but not in the picker (not synced yet)
    with pytest.raises(BeforeEffectError, match="找不到第 1 张"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and not ph.picker and ph.cancelled == 1


def test_bubble_without_images_fails_verify_so_executor_marks_unknown():
    # Fails if: no image read back in the chat (app sent only text) still counts as succeeded -> the publish instruction goes out and Muse replies CANNOT again
    ph = PhotoPhone([("reply", ["ok"])], album=_album(1), bubble_images=0)
    ctx = Ctx(ph)
    r = M.chat({"text": "x", "album": ALBUM, "photos": 1}, ctx)
    assert r["photos_sent"] == 1 and r["photos_seen"] == 0
    ok, detail = M.verify({"album": ALBUM, "photos": 1}, r, ctx)
    assert not ok and detail["photos_seen"] == 0


def test_capability_registers_album_params():
    # Fails if: muse.chat doesn't register album / photos (executor rejects the params, publishing can't pass them)
    cap = next(c for c in C.registry().capabilities if c.id == "muse.chat")
    ps = {p.name: p for p in cap.params}
    assert {"album", "photos"} <= set(ps) and not ps["album"].required and not ps["photos"].required


def test_parse_real_sent_bubble_with_image():
    # Fails if: "图片" nodes in the bubble aren't counted -> photos_seen always 0 (shape of a real device dump)
    xml = ("<hierarchy>" + _node("hatch-chat-view", kids=_node("hatch-message-user", kids=_node(
        clickable="true", kids=_node(desc="图片")) + _node(text="Hi Muse", cls="android.widget.TextView",
                                                          bounds="[162,742][984,1264]"))
        + _node("hatch-message-assistant-latest", kids=_node(text="RECEIVED 1 PHOTO", cls="android.widget.TextView"))
        + _node("hatch-message-input", "", "android.widget.EditText", "[180,1558][882,1710]", "true")) + "</hierarchy>")
    s = M.parse(xml)
    assert M.photos_seen(s, "Hi Muse") == 1 and M.reply_after(s, "Hi Muse") == (True, ["RECEIVED 1 PHOTO"])


def test_dst_repeated_wall_clock_second_is_not_sent():
    # Fails if: duplicates are judged only by Unix seconds -> during the DST fall-back hour another photo (the owner's private one) with the same wall-clock second has the same label and may be sent
    same = datetime(2026, 11, 1, 1, 30, 0)
    ph = PhotoPhone(album={"01.jpg": T0}, others=[T0 + 3600], wall={T0: same, T0 + 3600: same})
    with pytest.raises(BeforeEffectError, match="同一秒"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and not ph.picker
    ok = PhotoPhone([("reply", ["ok"])], album={"01.jpg": T0}, others=[T0 + 3600])   # normally an hour apart: send
    assert M.chat({"text": "x", "album": ALBUM}, Ctx(ok))["photos_seen"] == 1


def test_old_same_text_bubble_images_do_not_count_before_new_bubble_shows():
    # Fails if: before the new bubble appears and Muse starts generating, the image count of an old same-text bubble is taken -> missing images pass verify
    ph = PhotoPhone(["stream", "stream", "stream", ("reply", ["ok"]), ("reply", ["ok"])], album=_album(1),
                    history=[("user", ["photos again"]), ("muse", ["old"])], bubble_images=0, lag=2)
    ph.images[0] = 1                                           # the old same-text bubble has 1 image
    ctx = Ctx(ph)
    r = M.chat({"text": "photos again", "album": ALBUM, "photos": 1}, ctx)
    assert r["photos_seen"] == 0 and not M.verify({"album": ALBUM, "photos": 1}, r, ctx)[0]


def test_menu_point_over_clickable_or_pending_approval_is_not_blind_tapped():
    # Fails if: blind offset taps happen although the menu isn't in the dump -> with no menu, taps hit options / approval buttons on the chat page
    ph = PhotoPhone(album=_album(1), chip_at_menu=True)
    with pytest.raises(BeforeEffectError, match="盲点有风险"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert PhotoPhone.ATTACH not in ph.taps and ph.sent == []
    ph2 = PhotoPhone(album=_album(1))
    ph2.approval = True
    with pytest.raises(BeforeEffectError, match="允许"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph2))
    assert PhotoPhone.ATTACH not in ph2.taps and ph2.sent == []


def test_photos_hidden_until_scroll_are_recounted_after_collect():
    # Fails if: images are counted only before scroll-collecting -> when the image bubble is pushed off screen, a successful send records photos_seen=0 (unknown)
    ph = PhotoPhone([("reply", ["ok"]), ("reply", ["ok"])], album=_album(1), hide_images=True)
    ctx = Ctx(ph)
    r = M.chat({"text": "x", "album": ALBUM, "photos": 1}, ctx)
    assert r["photos_seen"] == 1 and M.verify({"album": ALBUM, "photos": 1}, r, ctx)[0]


def test_unreadable_screen_after_add_does_not_claim_attachments_removed():
    # Fails if: unreadable UI is taken as attachments cleared -> "removed" reported while images remain in the input box
    ph = PhotoPhone(album=_album(1), blind_after_add=True)
    with pytest.raises(BeforeEffectError, match="没确认移掉"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == []


def test_blank_album_is_plain_text_and_verifies():
    # Fails if: check_album treats a blank album as absent while verify treats it as a photo send -> a successful text send is recorded unknown
    ph = PhotoPhone([("reply", ["ok"])])
    ctx = Ctx(ph)
    r = M.chat({"text": "hi", "album": "  "}, ctx)
    assert "photos_sent" not in r and M.verify({"text": "hi", "album": "  "}, r, ctx)[0]


@pytest.mark.parametrize("cloud", ["com.google.android.apps.photos", None])
def test_picker_with_cloud_source_is_not_used(cloud):
    # Fails if: the picker includes a cloud album and selection proceeds -> a same-second private cloud photo not in the local media store is sent as the target; unreadable -> no risk taken either
    ph = PhotoPhone(album=_album(1), cloud=cloud)
    with pytest.raises(BeforeEffectError, match="云端"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and PhotoPhone.ATTACH not in ph.taps


def test_approval_appearing_during_media_query_is_seen_before_blind_tap():
    # Fails if: judging from a UI snapshot taken before the media query -> an "Allow" shown during the query is missed and a blind tap hits the approval when the menu doesn't open
    ph = PhotoPhone(album=_album(1), approval_on="query")
    with pytest.raises(BeforeEffectError, match="允许"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert PhotoPhone.ATTACH not in ph.taps and ph.sent == []


def test_approval_appearing_after_opening_menu_closes_menu_without_blind_tap():
    # Fails if: the chat page underneath isn't rechecked after opening "+" -> an "Allow" appearing at the blind-tap spot gets tapped
    ph = PhotoPhone(album=_album(1), approval_on="menu")
    with pytest.raises(BeforeEffectError, match="允许"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.taps.count(PhotoPhone.ATTACH) == 2 and PhotoPhone.MENU_PHOTOS not in ph.taps and not ph.menu


def test_focus_input_without_input_box_is_before_effect_and_removes_attachments(monkeypatch):
    # Fails if: _focus_input unpacks None when the input box isn't rendered -> TypeError skips attachment cleanup, images stay in the input box
    ph = PhotoPhone([("reply", ["ok"])], album=_album(1))
    real = M._focus_input
    monkeypatch.setattr(M, "_focus_input", lambda phone, s, sleep: real(phone, M.Screen(chat=True), sleep))
    with pytest.raises(BeforeEffectError, match="焦点.*图已移掉"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


def test_recount_counts_newest_same_text_bubble_not_older_one():
    # Fails if: scrolling back repeatedly / taking any same-text bubble on screen when recounting -> if the newest has no image, an older same-text bubble's images are counted and missing images pass verify
    ph = PhotoPhone(history=[("user", ["same caption"]), ("muse", ["RECEIVED"]), ("user", ["same caption"]),
                             ("muse", ["RECEIVED"])], window=3)
    ph.images[0] = 1                                         # the old one has an image, the new one (3rd) doesn't
    ph.sent = ["same caption"]
    assert M._recount(ph, "same caption", lambda s: None, 1) == 0
    ph.images[2] = 1
    assert M._recount(ph, "same caption", lambda s: None, 1) == 1


# ---------------- horizontal scrolling of the attachment strip ----------------

# Real uiautomator dumps from the MI 6: the strip after attaching 4 images (cell 4 half visible, no "移除附件") and the screen scrolled to the end, cropped as is.
def _tile(box, photo, remove=None):
    inner = _node(desc="查看图片", bounds=photo)
    if remove:
        inner += _node(clickable="true", bounds=remove[0], kids=_node(desc="移除附件", bounds=remove[1]))
    return _node(clickable="true", bounds=box, kids=inner)


def _strip_dump(*tiles):
    return ("<?xml version='1.0'?><hierarchy>"
            + _node("hatch-chat-view", kids=_node(bounds="[48,1294][1032,1558]", kids="".join(tiles))) + "</hierarchy>")


def _rm(x):
    return f"[{x - 72},1270][{x + 72},1414]", f"[{x - 36},1306][{x + 36},1378]"


STRIP_ADDED = _strip_dump(_tile("[72,1294][336,1558]", "[72,1294][336,1558]", _rm(288)),
                          _tile("[360,1294][624,1558]", "[360,1294][624,1558]", _rm(576)),
                          _tile("[648,1294][912,1558]", "[648,1294][912,1558]", _rm(864)),
                          _tile("[936,1294][1080,1558]", "[936,1294][1032,1558]"))
STRIP_END = _strip_dump(_tile("[0,1294][144,1558]", "[48,1294][144,1558]",
                              ("[24,1294][144,1414]", "[60,1306][132,1378]")),
                        _tile("[168,1294][432,1558]", "[168,1294][432,1558]", _rm(384)),
                        _tile("[456,1294][720,1558]", "[456,1294][720,1558]", _rm(672)),
                        _tile("[744,1294][1008,1558]", "[744,1294][1008,1558]", _rm(960)))


class DumpStrip(M.Phone):
    """One drag turns the just-attached screen into the scrolled-to-end one."""
    def __init__(self):
        self.xml, self.dragged = STRIP_ADDED, []

    def dump(self):
        return self.xml

    def drag(self, x1, y1, x2, y2, ms):
        self.dragged.append((x1, y1, x2, y2, ms))
        self.xml = STRIP_END


@pytest.mark.parametrize("want", [4, 5])
def test_real_strip_dumps_count_four_not_three(want):
    # Red if: only the "移除附件" on screen are counted (just after attaching only 3 show); or a half-scrolled, narrowed box is used as a position
    first = M.parse(STRIP_ADDED)
    assert len(first.attachments) == 3 and [x for x, _ in P._full_buttons(first)] == [288, 576, 864]
    end = M.parse(STRIP_END)
    assert len(end.attachments) == 4 and [x for x, _ in P._full_buttons(end)] == [384, 672, 960]
    ph = DumpStrip()
    got = P.count_attachments(ph, first, lambda s: None)[0]
    assert got == 4 and got != want or got == want == 4                        # really one missing (5 wanted), only 4 counted -> refuse to send
    x1, y1, x2, y2, ms = ph.dragged[0]
    assert y1 == y2 and 1294 < y1 < 1558 and 0 < x1 - x2 < 288 and ms >= 1000     # on a thumbnail, less than one cell, slow drag


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 10])
def test_album_of_any_size_is_counted_sent_and_verified(n):
    # Red if: a strip that doesn't fit counts as a wrong number (N≥4 all refused); after counting to the end "visible != N" refuses again before send
    ph = PhotoPhone([("reply", ["ok"])], album=_album(n))
    ctx = Ctx(ph)
    r = M.chat({"text": "x", "album": ALBUM, "photos": n}, ctx)
    assert r["photos_sent"] == n and r["photos_seen"] == n and ph.images == {0: n}
    assert M.verify({"album": ALBUM, "photos": n}, r, ctx)[0]
    assert (ph.drags > 0) == (n >= 3)                        # no drag needed when it doesn't fill the screen


def test_ten_photos_oldest_first_scrolls_back_without_dismissing_picker():
    # Red if: one swipe back crosses the whole grid -> the picker (bottom sheet) is dragged away and picking image 8 reports "读不到拍摄时间"
    alb = {f"{i + 1:02d}.jpg": T0 + 7 * i for i in range(10)}     # 01 is the oldest: after picking, scroll all the way up
    ph = PhotoPhone([("reply", ["ok"])], album=alb)
    r = M.chat({"text": "x", "album": ALBUM, "photos": 10}, Ctx(ph))
    assert r["photos_seen"] == 10 and ph.cancelled == 0


@pytest.mark.parametrize("n", [2, 3, 4, 10])
def test_one_attachment_really_missing_is_still_refused_and_cleared(n):
    # Red if: the criterion is relaxed to "count what shows / ≥1 is enough to send" -> sent with one missing
    ph = PhotoPhone([("reply", ["ok"])], album=_album(n), drop_on_add=1)
    with pytest.raises(BeforeEffectError, match=f"数到 {n - 1} 个附件,不是 {n} 个,已移掉"):
        M.chat({"text": "x", "album": ALBUM, "photos": n}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


@pytest.mark.parametrize("n", [4, 10])
def test_swallowed_drag_is_not_taken_as_end_of_strip(n):
    # Red if: one unmoved drag means the end -> a gesture that occasionally misses counts 4 as 3 and refuses the batch
    ph = PhotoPhone([("reply", ["ok"])], album=_album(n), eat_drags=1)
    assert M.chat({"text": "x", "album": ALBUM}, Ctx(ph))["photos_seen"] == n


def test_flinging_strip_cannot_be_counted_and_nothing_is_sent():
    # Red if: displacement beyond the finger movement (inertia / bounce) still accumulates -> wrong count, sent anyway
    ph = PhotoPhone([("reply", ["ok"])], album=_album(10), fling=40)
    with pytest.raises(BeforeEffectError, match="数不清有几个附件"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


def test_quick_reply_chip_over_menu_point_is_scrolled_away_not_tapped():
    # Red if: gives up when a quick reply at the end of a Muse message covers the "照片" spot (publish retries then go manual); or blind-taps and answers for Alex
    ph = PhotoPhone([("reply", ["ok"])], album=_album(1), chip_at_menu=True, chip_scrolls=True)
    r = M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert r["photos_seen"] == 1 and ph.scrolled_chat and ph.sent == ["x"]


@pytest.mark.parametrize("descs,want", [
    (["图片"], 1), (["图片，1/4", "图片，2/4", "图片，3/4", "图片，4/4"], 4),
    (["图片，1/10", "图片，2/10", "图片，3/10", "另外6张图片"], 10), (["图片，3/10"], 10),
    (["Photo, 1 of 2", "Photo, 2 of 2"], 2), (["图片，1/4", "图片，2/10"], 0)])
def test_bubble_image_total_comes_from_grid_labels(descs, want):
    # Red if: only the exact "图片" is recognized -> photos_seen=0 for 2+ images, a sent message is recorded unknown and the listing goes manual
    xml = ("<?xml version='1.0'?><hierarchy>" + _node("hatch-chat-view", kids=_node(
        "hatch-message-user", kids="".join(_node(desc=d) for d in descs) + _node(text="hi"))) + "</hierarchy>")
    assert M.parse(xml).msgs[0].images == want


@pytest.mark.parametrize("n,lost", [(10, 1), (10, 7), (4, 1), (2, 1)])
def test_attachment_lost_while_typing_is_caught_before_send(n, lost):
    # Red if: only what is visible is counted before send -> 10 dropping to 9 / 3 is sent anyway, the missing images noticed after sending
    ph = PhotoPhone([("reply", ["ok"])], album=_album(n), drop_on_type=lost)
    with pytest.raises(BeforeEffectError, match=f"附件 {n - lost}/{n},已清空,没发送"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == [] and ph.input == ""


@pytest.mark.parametrize("n", [4, 10])
def test_strip_rewound_by_keyboard_still_counts_and_sends(n):
    # Red if: the strip is assumed still at the end before send -> wrong count when the keyboard reset it, so 4+ images can never be sent
    ph = PhotoPhone([("reply", ["ok"])], album=_album(n), rewind_on_type=True)
    assert M.chat({"text": "x", "album": ALBUM}, Ctx(ph))["photos_seen"] == n


def test_extra_attachment_hidden_behind_swallowed_drag_is_refused():
    # Red if: an unmoved drag with the exact count means the end -> an extra off-screen image (maybe a private photo) is sent along
    ph = PhotoPhone([("reply", ["ok"])], album=_album(3), extra_on_add=1, eat_drags=1)
    with pytest.raises(BeforeEffectError, match="数到 4 个附件,不是 3 个"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


def test_attachment_appearing_while_typing_a_plain_message_blocks_send():
    # Red if: text-only send doesn't check attachments -> images that got into the input box while typing go to Muse; or gets deleted for the person
    ph = PhotoPhone([("reply", ["ok"])], album=_album(), add_on_type=1)
    with pytest.raises(BeforeEffectError, match="附件 1/0"):
        M.chat({"text": "hello"}, Ctx(ph))
    assert ph.sent == [] and len(ph.attached) == 1 and ph.input == ""


def test_strip_that_never_moves_is_not_counted_as_three():
    # Red if: two missed gestures mean the end -> the off-screen 4th image is not counted and it is sent as 3
    ph = PhotoPhone([("reply", ["ok"])], album=_album(3), extra_on_add=1, eat_drags=99)
    with pytest.raises(BeforeEffectError, match="数不清有几个附件"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


@pytest.mark.parametrize("at", [1, 3, 5])
def test_phone_error_during_strip_drag_removes_attachments(at):
    # Red if: a guard / disconnect error while dragging the strip escapes -> images stay in the input box and the next message is blocked by the leftover gate
    ph = PhotoPhone([("reply", ["ok"])], album=_album(4), drag_error_at=at)
    with pytest.raises(BeforeEffectError, match="incoming call.*已移掉"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == []


def test_attachment_added_while_typing_behind_the_old_end_is_counted():
    # Red if: counting before send goes back from where the strip stands -> a 5th appended on the right is missed, sent along when exactly 4 are counted
    ph = PhotoPhone([("reply", ["ok"])], album=_album(4), add_on_type=1)
    with pytest.raises(BeforeEffectError, match="附件 5/4"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == [] and ph.input == ""


def test_phone_error_after_typing_clears_the_draft_too():
    # Red if: a phone error while counting after typing removes images but not text -> the draft stays and every later muse.chat hits the draft gate
    probe = PhotoPhone([("reply", ["ok"])], album=_album(4))
    M.chat({"text": "x", "album": ALBUM}, Ctx(probe))
    ph = PhotoPhone([("reply", ["ok"])], album=_album(4), drag_error_at=probe.drags)   # the last drag = after typing
    with pytest.raises(BeforeEffectError, match="incoming call.*已移掉"):
        M.chat({"text": "x", "album": ALBUM}, Ctx(ph))
    assert ph.sent == [] and ph.attached == [] and ph.input == ""


def test_phone_error_before_typing_keeps_the_existing_draft():
    # Red if: a phone error while focusing the input box clears it in passing -> Alex's unsent draft is deleted
    class Ph(FakePhone):
        def dump(self):
            if self.focused:
                raise RuntimeError("incoming call")
            return super().dump()

    ph = Ph([("reply", ["ok"])], draft="alex's draft")
    with pytest.raises(BeforeEffectError, match="incoming call"):
        M.chat({"text": "hello"}, Ctx(ph))
    assert ph.input == "alex's draft" and ph.sent == [] and not any("KEYCODE_DEL" in e for e in ph.events)
