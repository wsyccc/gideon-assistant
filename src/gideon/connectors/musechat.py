# -*- coding: utf-8 -*-
"""muse.chat: Gideon says one sentence to Meta Muse, reads back its reply and archives the verbatim text on the NAS.

Entry point = the Meta AI app on the Android phone (com.facebook.aura, Muse chat), driven over Wi-Fi ADB from the server (Muse has no official API,
see docs/design/muse.md). The UI is located via stable uiautomator resource-ids (read on the real device):
`hatch-chat-view` / `hatch-message-input` / `hatch-send-button` / `hatch-message-user` /
`hatch-message-assistant(-latest)`; while generating there is `hatch-streaming-cursor` / `hatch-stop-button`.

All guardrails are in code (design: docs/design/muse-chat.md):
- Only the owner (actor=alex); text passes `idle.scrub` (address / phone / email / "I'm at home") or is rejected; only printable ASCII is sent
  (`adb input text` can't type Chinese); long messages are typed in chunks, and the input box is read back in full before tapping send.
- Shares the phone with check-in automation: takes `~/services/android-checkin/state/device.lock` (flock, non-blocking) + stays off the phone around check-in windows.
- Any error after tapping send is unknown (never resent); Muse won't open / login expired / reply timeout -> the system bot tells the owner.
- muse.chat never taps the "Allow" prompt Muse shows before calling a tool; reply status is recorded as approval; tapping after verification is muse.approve (museapprove.py).
- Turn the screen off (lock) when done.

Exception messages and owner notifications in this module are Chinese by design: they surface in owner-facing Lark cards /
system-bot DMs and are matched by callers and tests. On-screen labels matched on the phone (Chinese app UI) also stay Chinese.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ..core.executor import BeforeEffectError
from ._remote import RemoteOutcomeUnknown

PKG = "com.facebook.aura"
CHECKIN_HOME = Path("~/services/android-checkin").expanduser()
APPS_DIR = Path(__file__).resolve().parents[3] / "services/android_checkin/auto_checkin/autocheckin/apps"
TZ = ZoneInfo("America/Vancouver")
MAX_LEN = 1500            # max characters per message; longer text is split into several muse.chat calls
CHUNK = 80                # chars per `adb input text` chunk (long strings get truncated, measured on device)
OPEN_WAIT = 24            # seconds to wait for the chat view after opening the app
SEND_WAIT = 15            # wait for our own bubble after tapping send
REPLY_WAIT = 180          # wait for Muse to finish replying
POLL = 3
GUARD_MIN = 30            # minutes before/after a check-in window during which the phone is left alone
PHASE2_AFTER_H = 3        # how long after phase 2 is due the phone still counts as in use
CATEGORY = "muse.down"
UI_XML = "/sdcard/gideon_muse_ui.xml"   # not shared with the check-in framework's /sdcard/ui.xml
DUMP_OK = re.compile(r"UI hier\w* dumped to")   # Android's own misspelling "hierchary"
APPROVAL_WORDS = re.compile(r"^(allow( once| always| for this task)?|deny|don'?t allow|允许(一次|本次)?|拒绝|不允许|"
                            r"始终允许|仅此一次)$", re.I)
# Marker in the bottom bar of the Meta AI approval sheet: when the sheet is long and the buttons scroll off screen, only this remains
APPROVAL_MARK = re.compile(r"^(需要批准|needs? (your )?approval|approval (needed|required))$", re.I)
LOGIN_WORDS = re.compile(r"log ?in|sign ?in|continue as|登录|继续使用|password|密码", re.I)
# -- sending photos to Muse (on device: Chinese app UI; the picker is the Android 15 system PhotoPicker) --
ATTACH_DESC = re.compile(r"^(添加附件|add attachments?|attach(ments?)?)$", re.I)
REMOVE_DESC = re.compile(r"^(移除附件|remove attachments?)$", re.I)
PREVIEW_DESC = re.compile(r"^(查看图片|view (image|photo))$", re.I)  # thumbnails in the attachment strip (a half-shown cell has it too)
IMAGE_DESC = re.compile(r"^(图片|images?|photos?)$", re.I)       # images in sent bubbles (when only one was sent)
# With several the bubble is a 2x2 grid ("图片，1/10" … "图片，3/10" plus "另外6张图片" under "+6") → total = the N of i/N
IMAGE_OF = re.compile(r"^(?:图片|images?|photos?)\s*[，,]?\s*\d+\s*(?:/|of)\s*(\d+)$", re.I)
PICKER_ID = "com.android.providers.media.module:id/"


class MuseDown(BeforeEffectError):
    """Muse won't open / login expired (nothing typed yet): failed, and the owner is told."""


class PhoneBusy(BeforeEffectError):
    """Phone temporarily unavailable (check-in window / device.lock held): phone untouched, resolves by itself — callers must not count it as a failure.
    The message carries a fixed TAG: after the executor only str(e) remains in the receipt, so callers classify this failure with is_busy_msg (never re-probe later)."""
    TAG = "〔手机忙〕"

    def __init__(self, msg: str):
        super().__init__(msg if msg.startswith(self.TAG) else self.TAG + msg)


def is_busy_msg(msg: str) -> bool:
    """Whether an executor failed message is PhoneBusy (phone busy; shouldn't count as an attempt)."""
    return PhoneBusy.TAG in str(msg or "")


def phone_busy(now: datetime) -> str:
    """Whether the phone can be used now, decided without touching it -> reason; empty = usable. Checks check-in windows + briefly probes device.lock (released immediately)."""
    busy = checkin_busy(now)
    if busy:
        return f"{busy}前后不动手机"
    try:
        with DeviceLock():
            return ""
    except PhoneBusy as e:
        return str(e).removeprefix(PhoneBusy.TAG)


# ---------------- UI parsing (pure functions; tests feed XML directly) ----------------

@dataclass
class Msg:
    role: str            # user / muse
    texts: list[str]
    chips: list[str] = field(default_factory=list)   # tappable options in a reply (e.g. "Yes, run the check"), not body text
    y: int = field(default=0, compare=False)         # top edge of the topmost text on screen (used to tell "same message?" while scrolling down)
    images: int = field(default=0, compare=False)    # images in the bubble (content-desc "图片" = image, user bubble after sending photos)

    @property
    def text(self) -> str:
        return "\n".join(self.texts)


@dataclass
class Screen:
    chat: bool = False
    input_text: str = ""
    input_focused: bool = False
    input_xy: tuple[int, int] | None = None
    send_xy: tuple[int, int] | None = None
    streaming: bool = False
    msgs: list[Msg] = field(default_factory=list)
    approvals: list[str] = field(default_factory=list)   # approval button labels; when off screen only the bottom-bar marker "需要批准" (not tappable)
    texts: list[str] = field(default_factory=list)
    sig: tuple = ()          # message text + coordinates: only this tells whether we scrolled (same paragraphs at a new position = still scrolling)
    muse_profile: bool = False
    attach_box: tuple[int, int, int, int] | None = None     # the "add attachment" button left of the input box
    attachments: list[tuple[int, int]] = field(default_factory=list)   # visible "remove attachment" buttons (strip scrolls, ⛔ not the total)
    remove_boxes: list[tuple[int, int, int, int]] = field(default_factory=list)   # tappable boxes, one per entry of attachments
    previews: int = 0        # visible thumbnails (half-shown too): more than full remove buttons = strip overflows and scrolls
    clickables: list[tuple[int, int, int, int]] = field(default_factory=list)   # boxes of tappable controls (except the full-page container)
    picker: bool = False     # foreground is the system photo picker (not the chat page)
    healed: str = ""         # a blocking popup was dismissed while launching: which tier + which button
    descs: list[str] = field(default_factory=list)   # on-screen content-desc values (a login page title may live only here)


def _box(b: str) -> tuple[int, int, int, int] | None:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b or "")
    return tuple(map(int, m.groups())) if m else None


def _center(b: str) -> tuple[int, int] | None:
    box = _box(b)
    if not box:
        return None
    x1, y1, x2, y2 = box
    return (x1 + x2) // 2, (y1 + y2) // 2


def parse(xml: str) -> Screen:
    s = Screen()
    try:
        root = ET.fromstring(xml[xml.find("<"):xml.rfind(">") + 1] if "<" in xml else "")
    except ET.ParseError:
        return s
    messages = [n for n in root.iter("node") if n.get("resource-id", "").startswith(
        ("hatch-message-user", "hatch-message-assistant"))]
    parents = {c: p for p in root.iter() for c in p}
    in_msg = {d for m in messages for d in m.iter("node")}
    marker = ""
    for n in root.iter("node"):
        rid, text = n.get("resource-id", ""), n.get("text", "")
        if text:
            s.texts.append(text)
        if n not in in_msg and (d := n.get("content-desc", "").strip()):
            s.descs.append(d)
        if rid == "hatch-chat-view":
            s.chat = True
        elif rid == "hatch-message-input":
            s.input_xy = _center(n.get("bounds", ""))
            s.input_text = text if n.get("class", "").endswith("EditText") else ""
            s.input_focused = n.get("focused") == "true"
        elif rid == "hatch-send-button":
            s.send_xy = _center(n.get("bounds", ""))
        elif rid in ("hatch-streaming-cursor", "hatch-stop-button"):
            s.streaming = True
        elif rid.startswith(("hatch-message-user", "hatch-message-assistant")):
            texts, chips = [], []
            _walk(n, False, texts, chips)
            ys = [b[1] for d in n.iter("node") if d.get("text") and (b := _box(d.get("bounds", "")))]
            s.msgs.append(Msg("user" if "user" in rid else "muse", texts, chips, min(ys, default=0), _images(n)))
            s.sig += tuple((d.get("text"), d.get("bounds")) for d in n.iter("node") if d.get("text"))
        if rid.startswith(PICKER_ID):
            s.picker = True
        desc = n.get("content-desc", "").strip()
        if n not in in_msg and PREVIEW_DESC.match(desc):
            s.previews += 1
        if ATTACH_DESC.match(desc) and n.get("clickable") == "true":
            s.attach_box = _box(n.get("bounds", ""))
        elif REMOVE_DESC.match(desc) and (box := _box(_clickable_parent(n, parents))):
            s.attachments.append(((box[0] + box[2]) // 2, (box[1] + box[3]) // 2))
            s.remove_boxes.append(box)
        label = (text or n.get("content-desc", "")).strip()
        if (n.get("content-desc") == "打开Muse的主页" and n.get("class") == "android.widget.Button"
                and n.get("clickable") == "true" and not any(n in msg.iter() for msg in messages)):
            s.muse_profile = True
        # The "Allow / Deny" text nodes of an approval sheet are often not tappable; the parent is (observed on a real publish approval sheet);
        # text inside bubbles counts only if itself tappable (a "Deny" paragraph that happens to be in Muse's reply doesn't count).
        # Only Meta AI's own nodes: "Allow" of a system permission box / another app's overlay is not a Muse approval
        aura = n.get("package", PKG) == PKG
        if aura and APPROVAL_WORDS.match(label) and (n.get("clickable") == "true" or (
                n not in in_msg and _clickable_parent(n, parents))):
            s.approvals.append(label)
        elif aura and APPROVAL_MARK.match(label) and n not in in_msg and not marker:
            marker = label
        if n.get("clickable") == "true" and (b := _box(n.get("bounds", ""))) and (b[2] - b[0]) * (b[3] - b[1]) < 1080 * 1200:
            s.clickables.append(b)
    if marker and s.chat and not s.approvals:   # buttons scrolled off / not rendered yet but the "needs approval" bar is there: still waiting
        s.approvals.append(marker)
    return s


def _images(msg) -> int:
    """Number of images in a bubble: several → the total in the descriptions (cell mismatch = unreliable, 0); one → count nodes."""
    descs = [d.get("content-desc", "").strip() for d in msg.iter("node")]
    totals = {int(m.group(1)) for d in descs if (m := IMAGE_OF.match(d))}
    if totals:
        return totals.pop() if len(totals) == 1 else 0
    return sum(1 for d in descs if IMAGE_DESC.match(d))


def _clickable_parent(n, parents: dict) -> str:
    """The "remove attachment" content-desc sits on a non-tappable child View; the tappable one is its parent -> return that node's bounds."""
    while n is not None and n.get("clickable") != "true":
        n = parents.get(n)
    return n.get("bounds", "") if n is not None else ""


def _walk(node, in_click: bool, texts: list, chips: list) -> None:
    """Text inside a message node: under a tappable ancestor it's an option (Muse offers "Yes, run the check" when asking permission); the rest are paragraphs."""
    for c in node:
        click = in_click or c.get("clickable") == "true"
        if c.get("text"):
            (chips if click else texts).append(c.get("text"))
        _walk(c, click, texts, chips)


def chips_after(screen: Screen, sent: str) -> list[str]:
    idx = max((i for i, m in enumerate(screen.msgs) if m.role == "user" and norm(m.text) == norm(sent)), default=-1)
    return [c for m in _muse_run(screen.msgs[idx + 1:]) for c in m.chips]


def norm(t: str) -> str:
    return " ".join((t or "").split())


def _muse_run(msgs: list[Msg]) -> list[Msg]:
    """Consecutive Muse messages from the top, stopping at the next user message (replies after it belong to something else)."""
    out = []
    for m in msgs:
        if m.role == "user":
            break
        out.append(m)
    return out


def reply_after(screen: Screen, sent: str) -> tuple[bool, list[str]]:
    """-> (our message is on screen, Muse paragraphs after it and before the next user message). If ours scrolled off the top ->
    (False, Muse paragraphs from the top of the screen up to the first user message)."""
    idx = max((i for i, m in enumerate(screen.msgs) if m.role == "user" and norm(m.text) == norm(sent)), default=-1)
    after = screen.msgs[idx + 1:] if idx >= 0 else screen.msgs
    return idx >= 0, [t for m in _muse_run(after) for t in m.texts]


def next_user_shown(screen: Screen, sent: str) -> bool:
    """Whether the next user message after ours has appeared (used while scrolling down; if ours is off the top, any user message on screen comes after it)."""
    idx = max((i for i, m in enumerate(screen.msgs) if m.role == "user" and norm(m.text) == norm(sent)), default=-1)
    return any(m.role == "user" for m in screen.msgs[idx + 1:])


def users(screen: Screen) -> list[str]:
    return [norm(m.text) for m in screen.msgs if m.role == "user"]


def _paras_after(msgs: list[Msg], i: int) -> list[str]:
    return [t for m in _muse_run(msgs[i + 1:]) for t in m.texts]


def scrolled_down(prev: Screen, screen: Screen) -> tuple[list[Msg], bool, str]:
    """After scrolling down one screen -> (Muse messages after ours and before the next user message on screen, whether a new user message appeared at the bottom,
    our message: carried = still on screen / gone = off the top / doubt = undecidable). prev = previous screen (its last user message is ours — we stop as soon as
    a new one appears, so the invariant holds). The longest leading run on screen equal to a suffix of prev counts as carried over; ours is not identified by text alone, since the next
    message may be identical (scheduled prompts) -> it must also not have moved down (y not larger), and the paragraphs after it on the previous screen must be a prefix
    of those after it on this screen, else it's treated as new; nothing after it on the previous screen to compare -> doubt (caller stops and records truncation, never stitches)."""
    old, now = users(prev), users(screen)
    at = [i for i, m in enumerate(screen.msgs) if m.role == "user"]
    k = next((k for k in range(min(len(old), len(now)), 0, -1) if now[:k] == old[-k:]), 0)
    state = "gone"
    if k:
        j = max(i for i, m in enumerate(prev.msgs) if m.role == "user")
        was, cur = _paras_after(prev.msgs, j), _paras_after(screen.msgs, at[k - 1])
        if screen.msgs[at[k - 1]].y > prev.msgs[j].y or (was and cur[:len(was)] != was):
            k = 0
        else:
            state = "carried" if was else "doubt"
    start = at[k - 1] + 1 if k else 0
    return _muse_run(screen.msgs[start:]), k < len(now), state


def stitch(top: list[str], bottom: list[str]) -> tuple[list[str], bool]:
    """Stitch paragraphs of two adjacent screens, removing overlap -> (stitched, had overlap). No overlap = paragraphs may have been missed in between."""
    for k in range(min(len(top), len(bottom)), 0, -1):
        if top[-k:] == bottom[:k]:
            return top + bottom[k:], True
    return top + bottom, not top or not bottom


# ---------------- text and time gates ----------------

def check_text(text: str, *, request_id: str = "") -> str:
    from ..idle import scrub
    t = " ".join(str(text or "").split())
    if not t:
        raise BeforeEffectError("text 为空")
    if len(t) > MAX_LEN:
        raise BeforeEffectError(f"text 超过 {MAX_LEN} 字符,拆成几次说")
    bad = sorted({c for c in t if not (" " <= c <= "~")})
    if bad:
        raise BeforeEffectError("只能发英文可打印 ASCII(adb input text 打不出中文 / 表情):" + "".join(bad[:10]))
    if "%s" in t:
        raise BeforeEffectError("text 里不能有「%s」(adb input text 会把它当空格)")
    if "<" in t or ">" in t:                  # the app swallows <…> from bubbles as tags, so our message can't be recognized
        raise BeforeEffectError("text 里不能有尖括号 < >(Meta AI App 会把它从气泡里吞掉,读回认不出这句)")
    hits = scrub.check(t)
    if scrub.DEAL_PICKUP in hits and request_id.startswith("idle-ask-"):
        from ..idle.buyers import relay_deal_pickup
        try:
            address = relay_deal_pickup(t, request_id)
        except Exception as e:
            raise BeforeEffectError(f"查约见批准失败（{type(e).__name__}），Muse 这次没发") from None
        if address:
            hits = scrub.check(t, approved_pickup=address)
    if hits and request_id.startswith(("idle-rv-", "idle-pb-")):
        from ..idle.publish import owner_copy_allowed
        try:
            allowed = owner_copy_allowed(t, request_id)
        except Exception as e:
            raise BeforeEffectError(f"查定稿例外失败（{type(e).__name__}），Muse 这次没发") from None
        hits = scrub.check(t, allowed=allowed)
    if hits:
        raise BeforeEffectError("出站隐私闸命中:" + "、".join(hits) + "(地址 / 电话 / 邮箱 / 在家类不发给 Muse)")
    return t


def chunks(t: str, n: int = CHUNK) -> list[str]:
    return [t[i:i + n] for i in range(0, len(t), n)]


def shell_arg(chunk: str) -> str:
    """`adb shell` parses again in the phone's sh: wrap in single quotes, spaces -> %s (input text's space syntax)."""
    return "'" + chunk.replace(" ", "%s").replace("'", "'\\''") + "'"


# -- Input method: the phone's default Gboard was in Chinese pinyin mode, so `input text` English got converted to Chinese / full-width
#    (e.g. "Example Mall" -> Chinese characters, "." -> "。") and read-back mismatched repeatedly. Only the AOSP English keyboard is accepted (not Gboard: its current language mode can't be read) --
IME_OK = "com.android.inputmethod.latin/.LatinIME"
IME_GET = "settings get secure default_input_method"
IME_NAMES = {IME_OK: "AOSP 英文键盘",
             "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME": "Gboard"}


def ime_id(raw: str) -> str:
    """Normalize component names: `pkg/.Cls` and `pkg/pkg.Cls` are the same; unreadable / 'null' -> ""."""
    lines = (raw or "").strip().splitlines()
    s = lines[-1].strip() if lines else ""
    if "/" not in s or " " in s:
        return ""
    pkg, cls = s.split("/", 1)
    return f"{pkg}/{pkg + cls if cls.startswith('.') else cls}"


def ime_readable(raw: str) -> bool:
    """Settings actually read: a component name, or 'null' (no default IME set; should switch). adb disconnect / timeout errors or empty output = unreadable."""
    lines = (raw or "").strip().splitlines()
    return bool(lines) and (lines[-1].strip() == "null" or bool(ime_id(raw)))


def ime_name(raw: str) -> str:
    i = ime_id(raw)
    return next((v for k, v in IME_NAMES.items() if ime_id(k) == i), i or "读不到")


class ImeStuck(BeforeEffectError):
    """IME isn't the English keyboard and can't be switched (nothing typed yet): failed, and the owner is told."""


def ensure_ime(phone: Phone, ctx) -> str:
    """Read default_input_method before typing; not the AOSP English keyboard -> enable + set, then read back. Returns the previous IME name ("" = already correct).
    Can't switch -> ImeStuck (never type: a Chinese IME turns English into Chinese and the read-back is bound to mismatch).
    This is one of the exits to hook into the program-wide model fallback; for now the owner is told directly."""
    cur = phone.shell(IME_GET)
    if not ime_readable(cur):                 # adb disconnected / timeout: never treat it as "not the English keyboard" and switch
        raise BeforeEffectError(f"读不到手机输入法设置({_brief(cur)}),没打字、没发")
    if ime_id(cur) == ime_id(IME_OK):
        return ""
    phone.shell(f"ime enable {IME_OK}")
    phone.shell(f"ime set {IME_OK}")
    back = phone.shell(IME_GET)
    if not ime_readable(back):                # can't read back after switching != couldn't switch: don't report "read-back unchanged"
        raise BeforeEffectError(f"切输入法后读不回设置({_brief(back)}),不知道切没切成,没打字、没发")
    if ime_id(back) == ime_id(IME_OK):
        return ime_name(cur)
    st = _tell_alex(ctx, "输入法切不过去", f"MI 6 当前输入法是 {ime_name(back)}(切换前 {ime_name(cur)}),Gideon 切成 "
                     f"AOSP 英文键盘后读回没变;中文输入法会把发给 Muse 的英文转成中文,这句没打字、没发。\n"
                     "要你做什么:在 MI 6 设置 → 语言和输入法里把默认键盘换成 AOSP 英文键盘(被停用了就先启用)。\n"
                     f"(request_id {ctx.request_id})", key="ime")
    raise ImeStuck(f"输入法是 {ime_name(back)},切成 AOSP 英文键盘读回没变(已告诉 Alex,通知 {st}),没打字、没发")


def _brief(raw: str) -> str:
    return " ".join((raw or "").split())[:60] or "空输出"


def _mask(got: str) -> str:
    """Scrub read-back samples before they go into receipts / failure cards: address / phone / email / deal address masked; if the gate itself errors -> no sample.
    NFKC-normalize first, then mask: text mangled by the IME is full-width (alice＠example．com) and would slip past raw matching."""
    import unicodedata

    from ..idle import scrub
    try:
        out = scrub.hide_deal_pickup(unicodedata.normalize("NFKC", got), "[已隐藏]")
        for _, v in scrub.findings(out):
            out = out.replace(v, "[已隐藏]")
        return out
    except Exception as e:
        return f"(隐私闸出错 {type(e).__name__},不给样例)"


def readback_why(typed: str, got: str, ime: str = "") -> str:
    """Reason for the input read-back mismatch + read-back sample (first 80 chars), so IME problems are obvious at a glance. Reason comes first (callers often cut to 120 chars)."""
    alien = "".join(dict.fromkeys(c for c in got if not 32 <= ord(c) < 127))   # uses the raw read-back (never the Chinese in mask markers)
    raw, n, got = got, len(got), _mask(got)
    if alien:
        why = f"疑似输入法把英文转成中文 / 全角(读回有非英文字符「{alien[:8]}」;输入法 {ime or '读不到'})"
    elif not n:
        why = "读回是空的(字没打进输入框)"
    elif typed.startswith(raw):              # compare with the raw read-back (the masked sample won't match the original)
        why = "读回少了后半截(疑似打字被截断)"
    else:
        why = "读回与原文不同"
    return f"{why};打了 {len(typed)} 字符,读回 {n};读回前 80 字「{got[:80]}」"


_WD = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def checkin_busy(now: datetime, *, apps_dir: Path = APPS_DIR, state_dir: Path = CHECKIN_HOME / "state") -> str:
    """Time windows when check-in needs the phone -> reason; empty = phone usable. Source of truth = the check-in app JSON's phase1_start / phase1_window_seconds
    and state/<app>_phase2_due.txt (never copy a schedule here)."""
    guard = timedelta(minutes=GUARD_MIN)
    local = now.astimezone(TZ)
    apps = sorted(apps_dir.glob("[!_]*.json"))
    if not apps:                              # schedule unreadable = unknown when check-in uses the phone: never treat as idle
        return f"打卡时间表读不到({apps_dir})"
    for p in apps:
        try:
            conf = json.loads(p.read_text(encoding="utf-8"))
            st = conf.get("phase1_start") or {}
            win = timedelta(seconds=int(conf.get("phase1_window_seconds") or 0))
            hour = int(st.get("hour", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            return f"打卡时间表 {p.name} 读不了"
        if st.get("weekday") not in _WD:
            return f"打卡时间表 {p.name} 没有有效的 phase1_start"
        for d in range(-8, 2):
            day = local.date() + timedelta(days=d)
            if day.weekday() != _WD[st["weekday"]]:
                continue
            start = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
            if start - guard <= local <= start + win + guard:
                return f"{p.stem} 打卡阶段 1 时段({start:%a %H:%M} 起)"
    for due_p in sorted(state_dir.glob("*_phase2_due.txt")):
        try:
            due = datetime.fromtimestamp(int(due_p.read_text().strip()), TZ)
        except (OSError, ValueError):
            return f"打卡阶段 2 预约 {due_p.name} 读不了"
        if due - guard <= local <= due + timedelta(hours=PHASE2_AFTER_H):
            return f"{due_p.name.split('_')[0]} 打卡阶段 2 到点({due:%a %H:%M})"
    return ""


# ---------------- phone ----------------

class Phone:
    """Tests inject a fake; the real device is AdbPhone."""

    def wake(self) -> None: ...
    def open(self) -> None: ...
    def dump(self) -> str: ...
    def tap(self, x: int, y: int) -> None: ...
    def type(self, chunk: str) -> None: ...
    def key(self, codes: str) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int) -> None: ...
    def drag(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None: self.swipe(x1, y1, x2, y2)   # slow drag (no fling)
    def shell(self, cmd: str) -> str: return ""
    def screenshot(self, path: Path) -> bool: return False
    def done(self) -> None: ...
    def done_again(self) -> None: self.done()


def adb_bin() -> str:
    return os.environ.get("ADB") or shutil.which("adb") or str(Path("~/opt/platform-tools/adb").expanduser())


class AdbPhone(Phone):
    """Reuses the check-in framework's Adb (wake / PIN unlock with read-back / screen-off with read-back), with commands via ctx.run; no mDNS (network audits would flag a new port)."""

    def __init__(self, ctx):
        root = str(APPS_DIR.parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from autocheckin.adb import Adb, AdbError

        state = CHECKIN_HOME / "state"
        run, adb = ctx.run, adb_bin()

        class _Adb(Adb):
            def _run(self, *args):
                rc, out, err = run(["env", "ADB_MDNS=0", adb, *args], timeout=60)
                return rc, (out or "") + (err or "")

            def lock_pin(self):
                try:
                    return (state / "lock_pin.txt").read_text().strip() or None
                except FileNotFoundError:
                    return None

            def wifi_target(self):
                try:
                    return (state / "adb_wifi.txt").read_text().strip() or None
                except FileNotFoundError:
                    return None

        self.a, self.err = _Adb(), AdbError

    def wake(self) -> None:
        if not self.a.ok():
            tgt = self.a.wifi_target()
            if tgt:
                self.a._run("connect", tgt)
            if not self.a.ok():
                raise BeforeEffectError("手机不在线(adb 没有唯一在线设备),Muse 这次没发")
        self.woke = True                      # from here on the screen was touched: done() must turn it off and read back
        try:
            self.a.wake()
        except self.err as e:                # UnlockError is also an AdbError; screen-off is handled by chat()'s _finish
            raise BeforeEffectError(f"手机唤醒 / 解锁失败:{e}") from None

    def open(self) -> None:                   # never force-stop: Muse may still be answering the previous message
        self.a.shell(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1")
        try:                                  # monkey's cleanup calls thawRotation: re-lock portrait and read back
            self.a.lock_portrait()
        except self.err as e:
            raise BeforeEffectError(f"拉起 Meta AI 后竖屏锁不住:{e}") from None

    def dump(self) -> str:
        """Never use Adb.dump_ui: when a dump fails it cats the old file, and two identical stale snapshots look like "reply finished". Delete the old file first
        (no dump if it can't be deleted); no success marker / not <hierarchy -> unreadable (""). On this phone a failed write still says "dumped to", so deleting the file is the main gate."""
        out = self.a.shell(f"rm -f {UI_XML} && uiautomator dump {UI_XML}")
        if not DUMP_OK.search(out or ""):
            return ""
        xml = self.a.shell(f"cat {UI_XML}") or ""
        return xml if "<hierarchy" in xml else ""

    def tap(self, x, y):
        self.a.tap(x, y)

    def type(self, chunk):
        self.a.shell("input text " + shell_arg(chunk))

    def key(self, codes):
        self.a.shell(f"input keyevent {codes}")

    def swipe(self, x1, y1, x2, y2):
        self.a.swipe(x1, y1, x2, y2, 500)

    def drag(self, x1, y1, x2, y2, ms):
        self.a.swipe(x1, y1, x2, y2, ms)

    def shell(self, cmd):
        return self.a.shell(cmd) or ""

    def screenshot(self, path: Path) -> bool:
        """Screenshot to a phone temp file -> pull to local path -> delete on the phone. Failure = False, never raises (it's only supporting evidence).
        Stored in /data/local/tmp: /sdcard would show up in the album's "Recent" and mix into the photo picker used for sending photos."""
        remote = "/data/local/tmp/gideon_muse_shot.png"
        try:
            self.a.shell(f"rm -f {remote} && screencap -p {remote}")
            rc, _ = self.a._run("pull", remote, str(path))
            return rc == 0 and path.exists() and path.stat().st_size > 0
        except Exception:                     # the screenshot is only evidence: any failure counts as "no screenshot", never masking the original error
            return False
        finally:
            try:
                self.a.shell(f"rm -f {remote}")
            except Exception:                 # phone offline, can't delete: the temp file is in /data/local/tmp, not in the album
                pass

    OFF = ("Asleep", "Dozing")                # Dreaming = screensaver on, doesn't count as off

    def _wakefulness(self) -> str:
        m = re.search(r"mWakefulness=(\w+)", self.a.shell("dumpsys power") or "")
        return m.group(1) if m else ""

    def done(self) -> None:
        if not getattr(self, "woke", False):  # phone never connected / screen never touched: nothing to turn off
            return
        self.a.sleep_screen()
        w = self._wakefulness()
        if w not in self.OFF:                 # unreadable (disconnect / dumpsys failure) / Awake / Dreaming all count as not confirmed off
            raise self.err(f"熄屏后读回 {w or '读不到 mWakefulness'}")

    def done_again(self) -> None:
        """Second attempt of _finish: read back first (the first read-back may just have glitched while the screen is off); still on / unreadable -> only send KEYCODE_SLEEP (223, idempotent).
        Never go through sleep_screen again: its power-key fallback turns the screen ON if it went off between reading Awake and the key arriving."""
        if not getattr(self, "woke", False):
            return
        self.a.release_stayon()               # the first attempt may have dropped before releasing stay-awake: with USB plugged in the screen would never sleep (idempotent)
        if self._wakefulness() in self.OFF:
            return
        from autocheckin.adb import SLEEP
        self.a.shell("input keyevent 223")
        SLEEP(1.2)
        w = self._wakefulness()
        if w not in self.OFF:
            raise self.err(f"熄屏后读回 {w or '读不到 mWakefulness'}")


class DeviceLock:
    """Device lock shared by check-in phase1 / phase2 / manual debugging (same lock as device_lock in alex/_env.sh); non-blocking, skip if held."""

    def __init__(self, path: Path = CHECKIN_HOME / "state" / "device.lock"):
        self.path, self.f = path, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.f.close()
            raise PhoneBusy("手机正被打卡 / 别的流程占用(device.lock),Muse 这次没发,稍后再说") from None
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


# ---------------- archive (NAS gideon DB gideon.muse_turn, migration 0019) ----------------

@dataclass
class Archive:
    pg: object
    schema: str = "gideon"

    def put(self, request_id: str, role: str, body: str, status: str = "", meta: dict | None = None) -> None:
        from ..dev.backlogdb import lit
        self.pg.run(f"INSERT INTO {self.schema}.muse_turn (request_id, role, body, status, meta) VALUES "
                    f"({lit(request_id)}, {lit(role)}, {lit(body)}, {lit(status)}, "
                    f"{lit(json.dumps(meta or {}, ensure_ascii=False))}::jsonb) "
                    f"ON CONFLICT (request_id, role) DO NOTHING;")

    def ping(self) -> None:
        """Pre-send probe: DB reachable, table present, role can read (raises if not -> caller turns it into failed, nothing sent)."""
        self.pg.run(f"SELECT count(*) FROM {self.schema}.muse_turn WHERE false;")

    def get(self, request_id: str) -> list[dict]:
        from ..dev.backlogdb import lit
        out = self.pg.run(f"SELECT coalesce(jsonb_agg(jsonb_build_object('role', role, 'body', body, 'status', status, "
                          f"'created', created) ORDER BY id), '[]'::jsonb) FROM {self.schema}.muse_turn "
                          f"WHERE request_id = {lit(request_id)};")
        return json.loads(out or "[]")


def default_archive() -> Archive | None:
    """pytest / no DB configured -> None (tests never touch the real DB)."""
    if "pytest" in sys.modules:
        return None
    from ..dev import backlogdb as BD
    from ..hostid import host_id
    conf = BD.load_conf(Path(__file__).resolve().parents[3])
    if conf is None:
        return None
    return Archive(BD.pg_for(conf, host_id(), appname="gideon-muse"), conf.schema)


def archive_peek(rid: str, body: str, meta: dict, archive: Archive | None = None) -> bool:
    """Archive a Muse reply read by peek (peek bypasses the executor, so fully read replies were previously missing from muse_turn): write a role=muse,
    status=done row, then read back and compare the text; -> whether the DB row holds this text. Same rid with different text (ON CONFLICT, nothing written) -> False. Raises if the DB is unreachable."""
    ar = archive or default_archive()
    if ar is None:
        raise BeforeEffectError("没连上群晖 gideon 库(对话归档)")
    ar.put(rid, "muse", body, "done", meta)
    return any(r.get("role") == "muse" and r.get("body") == body for r in ar.get(rid))


def _archive(ctx) -> Archive:
    ar = getattr(ctx, "muse_archive", None) or default_archive()
    if ar is None:
        raise BeforeEffectError("没连上群晖 gideon 库(对话归档),Muse 这次没发")
    return ar


def _tell_alex(ctx, what: str, detail: str, key: str = "down", images=()) -> str:
    """DM the owner via the system bot (notify.toml category muse.down); a notification failure must not mask the original error. key distinguishes different causes within one call
    (after an IME failure the screen-off may also fail: the same notification request_id would be swallowed as a replay by the executor).
    key goes before request_id and is on every message: suffix concatenation could collide across requests (request x's -screen = request x-screen's)."""
    push = getattr(ctx, "muse_push", None)
    if push is None:
        from ..notifyclient import push
    def send(rid: str, text: str, **kw) -> str:
        try:
            return push(f"Muse {what}", text[:600], CATEGORY, request_id=rid, **kw)
        except Exception as e:
            return f"error:{type(e).__name__}"
    st = send(f"muse-down-{key}-{ctx.request_id}", detail, **({"images": list(images)} if images else {}))
    if images and st == "failed":
        # The message with the image definitely didn't go out (image upload failure is a pre-send failure, text lost too): resend as text only so the owner gets something.
        # Only on failed: exceptions / unknown may have been delivered, so never resend duplicates. Uses a different prefix (muse-downtext-) so it never collides with another request's first send
        st = send(f"muse-downtext-{key}-{ctx.request_id}", detail.replace("截图附上。", "截图没发出去。")) + "(截图没发出去)"
    return st


# ---------------- capability ----------------

def chat(params: dict, ctx) -> dict:
    from ..idle import scrub

    if ctx.actor != "alex":
        raise BeforeEffectError("muse.chat 只认 Alex(Muse 能替他在 Marketplace 动手)")
    text = check_text(params.get("text", ""), request_id=ctx.request_id)
    from .musephoto import check_album
    album, n_photos = check_album(params)
    busy = (getattr(ctx, "muse_busy", None) or checkin_busy)(ctx.now())
    if busy:
        raise PhoneBusy(f"{busy}前后不动手机,Muse 这次没发,稍后再说")
    archive = _archive(ctx)
    try:
        archive.ping()
    except Exception as e:
        raise BeforeEffectError(f"群晖 gideon 库(对话归档)连不上:{type(e).__name__},Muse 这次没发") from None
    sleep = getattr(ctx, "muse_sleep", None) or time.sleep
    with getattr(ctx, "muse_lock", None) or DeviceLock():
        phone = getattr(ctx, "muse_phone", None) or AdbPhone(ctx)
        try:
            phone.wake()
            out = _converse(phone, text, ctx, archive, sleep, private_pickup=scrub.has_deal_pickup(text),
                            album=album, n_photos=n_photos)
        except BaseException:
            _finish(phone, ctx)
            raise
        if not _finish(phone, ctx):
            out["screen_off"] = False
        return out


SCREEN_RETRY_WAIT = 3     # seconds to wait before retrying screen-off after a failed read-back


def _finish(phone: Phone, ctx) -> bool:
    """Screen off + read back; if the first attempt fails, retry once ourselves (one adb glitch self-heals without disturbing the owner);
    both fail (phone may stay on, unlocked) -> tell the owner what to do; never swallow it."""
    try:
        phone.done()
        return True
    except Exception:
        (getattr(ctx, "muse_sleep", None) or time.sleep)(SCREEN_RETRY_WAIT)
    try:
        phone.done_again()                    # read back first; still on -> only the SLEEP key (never the power key, see AdbPhone.done_again)
        return True
    except Exception as e:
        err = e
    _tell_alex(ctx, "用完手机没熄屏", f"Gideon 跟 Muse 说完话后 MI 6 熄屏 / 锁屏读回两次都失败,手机可能一直亮着、没锁。\n"
                                     "要你做什么:看一眼 MI 6,亮着就按一下电源键锁屏。\n"
                                     f"({type(err).__name__}:{str(err)[:120]};request_id {ctx.request_id})", key="screen")
    return False


def _ready(phone: Phone, sleep, ctx) -> Screen:
    """Launch the app and wait for the chat page. If a feature-intro / onboarding popup blocks it (e.g. a "voice chat is here" popup):
    the code tier first taps known "以后再说 / Not now…" buttons; unknown ones go to the model tiers to pick a safe button (musepopup);
    only if all fail is the owner told, with the popup title verbatim + screenshot. Login pages / Muse approval sheets / generation in progress are never touched."""
    from . import musepopup as MP
    from .musephoto import _cancel_picker, parse_picker
    phone.open()
    s, xml = Screen(), ""
    cancelled = dismissed = 0
    healed, tapped = "", []
    for _ in range(max(1, OPEN_WAIT // POLL)):
        sleep(POLL)
        xml = phone.dump()
        s = parse(xml)
        if s.picker and not s.chat and cancelled < 2:
            # A system photo picker left over from an interrupted run covers the chat page (it's in the app's task stack; launching the app returns to it;
            # tapping chat coordinates would hit photo cells): tap "Cancel" — this only drops an unconfirmed selection, not a chat draft
            _cancel_picker(phone, parse_picker(xml), sleep)
            cancelled += 1
            continue
        if s.chat and s.input_xy and not s.streaming:
            s.healed = healed
            return s
        if dismissed < 2 and _popup_like(s) and (b := MP.known_dismiss(MP.parse(xml))):
            phone.tap(*b.xy)                  # code tier: known "not now"-type buttons (never "enable feature" types, musepopup.FORBIDDEN)
            dismissed += 1
            healed = f"程序:{MP.plain(b.label)}"
            tapped.append(b.label)
    if s.chat and s.streaming:
        raise BeforeEffectError("Muse 还在回上一句,这次没发,稍后再说")
    notes: list[str] = []
    if _popup_like(s) and MP.parse(xml).safe:
        r = MP.heal(phone, xml, sleep, ctx, _settle,          # model tiers: Qwen -> Codex -> agy -> Claude, read back by code
                    lambda x: _popup_like(parse(x)), tried=tapped)
        s = parse(r.xml or xml)
        if r.healed or (s.chat and s.input_xy):  # fixed, or the popup left while the model was thinking (re-read before tapping shows the chat page)
            if s.streaming:
                raise BeforeEffectError("Muse 还在回上一句,这次没发,稍后再说")
            s.healed = r.healed or "弹窗自己消失了"
            return s
        xml, notes = r.xml or xml, r.notes
    login = _login(s)                         # judge by the last screen (after a model-tier tap it may have become a login page)
    what, why = ("登录失效", "Meta AI App 打开是登录页") if login else ("打不开", "Meta AI App 没出现 Muse 聊天界面")
    pop = MP.parse(xml)
    seen = MP.describe(pop)
    # Screenshot only Meta AI's own popups: login page (account) / photo picker (album) / screens mixed with other apps or system UI are never captured (xml only)
    shot = MP.snapshot(phone, xml, ctx.request_id, getattr(ctx, "muse_snap_dir", None),
                       shoot=_popup_like(s) and not pop.foreign)
    tried = (f"Gideon 试过关掉它没成({';'.join(notes)[:200]})。" if notes else
             "Gideon 点过「以后再说」类按钮没关掉。" if dismissed else "")
    detail = (f"{why}(MI 6),Gideon 这句没发出去。" + (f"{seen}。" if seen else "") + tried
              + ("截图附上。" if shot else "") + "需要你在手机上打开 Meta AI 看一眼"
              + ("并重新登录。" if login else "。") + f"(request_id {ctx.request_id})")
    st = _tell_alex(ctx, what, detail, images=[(shot, "MI 6 当时的屏幕")] if shot else ())
    raise MuseDown(f"Muse {what}:{why}" + (f";{seen}" if seen else "") + f";已告诉 Alex(通知 {st}),这次没发")


def _popup_like(s: Screen) -> bool:
    """No chat input box, and not a Muse approval sheet / photo picker / login page / generating — possibly a popup blocking the chat page
    (never tap "Not now" on a login page: the owner should log in again; during generation the input box may be temporarily absent, so don't tap around)."""
    return (not (s.chat and s.input_xy) and not s.approvals and not s.picker and not s.streaming
            and not _login(s))


def _login(s: Screen) -> bool:
    """Login page: login words in text or content-desc (the title may only be in the accessibility description)."""
    return any(LOGIN_WORDS.search(t) for t in s.texts + s.descs)


def _settle(phone: Phone, sleep, tries: int = 3) -> tuple[bool, str]:
    """Read back after tapping a popup button: did the chat page (with input box) come back -> (back, last screen xml)."""
    xml = ""
    for _ in range(tries):
        sleep(POLL)
        xml = phone.dump()
        s = parse(xml)
        if s.chat and s.input_xy:
            return True, xml
    return False, xml


def _screen(phone: Phone, sleep, tries: int = 3) -> Screen:
    """uiautomator dump occasionally fails (during animation: could not get idle state) -> empty Screen; dump again if the chat page can't be read."""
    s = Screen()
    for i in range(tries):
        s = parse(phone.dump())
        if s.chat:
            return s
        sleep(1)
    return s


def _focus_input(phone: Phone, s: Screen, sleep) -> Screen:
    """Right after launching from the lock screen, the first tap on the input box often doesn't take focus (text typed into nowhere, read-back 0); type only after reading back focused."""
    for _ in range(3):
        if not s.input_xy:                    # input box not rendered: never unpack None into a TypeError (that would skip attachment cleanup)
            break
        phone.tap(*s.input_xy)
        sleep(1.5)
        s = _screen(phone, sleep)
        if s.input_focused and s.input_xy:
            return s
    raise BeforeEffectError("点了 3 次输入框都没拿到焦点,没打字、没发送")


def _clear_input(phone: Phone, n: int) -> None:
    phone.key("KEYCODE_MOVE_END")
    for i in range(0, n + 5, 50):
        phone.key(" ".join(["KEYCODE_DEL"] * 50))


def _converse(phone: Phone, text: str, ctx, archive: Archive, sleep, *, private_pickup: bool = False,
              album: str = "", n_photos: int | None = None) -> dict:
    from .musephoto import _left, _try_remove, attach_album, recount
    ime_was = ensure_ime(phone, ctx)            # before launching the app: if the IME can't be switched, don't touch Muse
    s = _ready(phone, sleep, ctx)
    healed = s.healed
    if private_pickup and not s.muse_profile:
        raise BeforeEffectError("找不到 Muse 会话身份，成交地址未发送")
    if s.attachments:                           # unsent attachments above the input box aren't ours: never delete them for anyone, and don't send them along
        raise BeforeEffectError(f"Muse 输入框上方有 {len(s.attachments)} 个没发出的附件,Gideon 不动它,这次没发")
    photos = 0
    if album:
        if norm(s.input_text):                  # check for a draft before attaching images: with a draft, leave the UI alone
            raise BeforeEffectError("Muse 输入框里有没发出的草稿,Gideon 不动它,这次没发;清掉或发掉后再说")
        s, photos = attach_album(phone, s, album, n_photos, sleep)
    typing = False                              # before typing starts, what is in the input box is not ours ⛔ clear it
    try:
        s = _focus_input(phone, s, sleep)
        if private_pickup and not s.muse_profile:
            raise BeforeEffectError("聚焦后找不到 Muse 会话身份，成交地址未发送")
        if norm(s.input_text):                  # someone else's (the owner's) unsent draft: never delete it for them
            raise BeforeEffectError("Muse 输入框里有没发出的草稿,Gideon 不动它,这次没发;清掉或发掉后再说")
        typing = True
        for c in chunks(text):
            phone.type(c)
            sleep(0.5)
        sleep(1)
        s = _screen(phone, sleep)
        seen = len(s.attachments)                       # text only: attachments that appear while typing are not sent along either
        if photos and norm(s.input_text) == text:       # the strip does not show everything: recount fully before tapping send
            seen, s = recount(phone, s, sleep)
        if norm(s.input_text) != text or not s.send_xy or seen != photos:
            _clear_input(phone, max(len(s.input_text), len(text)))
            why = readback_why(text, norm(s.input_text), ime_name(phone.shell(IME_GET))) \
                if norm(s.input_text) != text else "输入框文字对上了但没出发送键 / 附件数不对"
            raise BeforeEffectError(f"输入框读回对不上:{why};附件 {'数不清' if seen is None else seen}/{photos},已清空,没发送")
    except Exception as e:                      # send not tapped yet: clear both text and images so they don't block / join the next message
        why = str(e)
        if not isinstance(e, BeforeEffectError):        # phone guard / disconnect: the text was not cleared as on the mismatch path
            why = f"发送前出错({type(e).__name__}:{e}),没发送"
            if typing:
                try:
                    _clear_input(phone, len(text))
                except Exception:
                    why += ";输入框里可能还留着这句草稿"
        if photos:
            why += f";图{_left(_try_remove(phone, sleep))}"
        raise BeforeEffectError(why) from None
    if private_pickup:
        try:
            if not s.muse_profile:
                raise BeforeEffectError("发送前找不到 Muse 会话身份，成交地址未发送")
            check_text(text, request_id=ctx.request_id)
        except BeforeEffectError as e:
            _clear_input(phone, len(text))
            if photos:
                raise BeforeEffectError(f"{e};图{_left(_try_remove(phone, sleep))}") from None
            raise
    before = _count_mine(s, text)
    phone.tap(*s.send_xy)
    # -- from here on it has been sent: any surprise is unknown, never resend --
    try:
        out = _await_reply(phone, text, ctx, archive, sleep, before, photos=photos, album=album)
        if ime_was:
            out["ime_switched_from"] = ime_was  # this time the IME was switched from it to the AOSP English keyboard (audit trail)
        if healed:
            out["popup_dismissed"] = healed     # a blocking popup was dismissed while launching: which tier + which button (audit trail)
        return out
    except BeforeEffectError as e:
        raise RemoteOutcomeUnknown(f"已点发送,之后出错:{e}") from None


def _count_mine(s: Screen, text: str) -> int:
    return sum(1 for m in s.msgs if m.role == "user" and norm(m.text) == norm(text))


def photos_seen(s: Screen, text: str) -> int:
    """Number of images in the last on-screen bubble of our own message (not on screen = 0)."""
    mine = [m for m in s.msgs if m.role == "user" and norm(m.text) == norm(text)]
    return mine[-1].images if mine else 0


def _await_reply(phone: Phone, text: str, ctx, archive: Archive, sleep, before: int = 0, *, photos: int = 0,
                 album: str = "") -> dict:
    """Sent confirmation = input box cleared (attachments cleared too when sending images) and (more bubbles with the same text than before sending, or Muse started generating) — with the same text in history,
    only checking "the text is on screen" would treat an old reply as this one's. When sending images, the image count in our bubble is read back too (photos_seen,
    max seen while waiting for the reply: long replies push the bubble off screen); mismatch is judged by verify and the executor records unknown (never resends)."""
    started, seen = False, 0
    for _ in range(max(1, SEND_WAIT // POLL)):
        sleep(POLL)
        s = _screen(phone, sleep)
        mine, paras = reply_after(s, text)
        if (s.chat and not norm(s.input_text) and not (photos and s.attachments)
                and (_count_mine(s, text) > before or s.streaming)):
            started = s.streaming or (mine and bool(paras))
            seen = photos_seen(s, text) if _count_mine(s, text) > before else 0
            break
    else:
        raise RemoteOutcomeUnknown("点了发送但没读回这句话发出去(输入框没清空 / 没出现新气泡),结果不明,⛔ 不重发")
    archive.put(ctx.request_id, "gideon", text, "sent", {"album": album, "photos": photos} if photos else None)
    status, last = "timeout", None
    for _ in range(REPLY_WAIT // POLL):
        s = parse(phone.dump())
        mine, paras = reply_after(s, text)
        if photos and _count_mine(s, text) > before:   # before the new bubble appears the same-text bubble on screen is old: never take its image count
            seen = max(seen, photos_seen(s, text))
        started = started or s.streaming or (mine and bool(paras))
        if s.approvals:
            status = "approval"
            if not mine:                        # our message isn't on screen: paragraphs on screen aren't necessarily replies to it, never attribute them
                paras = []
            break
        if started and not s.streaming and s.msgs and s.msgs[-1].role == "muse" and (paras or not mine):
            if paras == last:                   # identical twice in a row = reply finished
                status = "done"
                break
            last = paras
        sleep(POLL)
    truncated, chips = False, chips_after(s, text)
    if status in ("done", "timeout"):
        paras, truncated, chips, found = _collect(phone, text, sleep)
        if photos and seen < photos and found:  # the image bubble was pushed off screen: _collect scrolled back to our message; images sit above the text, so scroll back a bit more to count
            seen = max(seen, _recount(phone, text, sleep, photos))
        if not found:                           # our message not found on screen: paragraphs read aren't necessarily the reply to it
            status = "unmatched"
    reply = "\n".join(paras + ([f"[等待允许:{' / '.join(s.approvals)}]"] if status == "approval" else []))
    archive.put(ctx.request_id, "muse", reply, status,
                {"truncated": truncated, "approvals": s.approvals, "suggestions": chips})
    out = {"ok": True, "sent": text, "reply": reply, "reply_status": status, "truncated": truncated}
    if photos:
        out.update(album=album, photos_sent=photos, photos_seen=seen)
    if chips:                                    # never tap for the owner; hand them to the caller as-is
        out["suggestions"] = chips
    # timeout never DMs the owner (a "Muse didn't finish" card saying "nothing to do" is pure noise): a single incomplete reply is only archived and
    # returned with reply_status to the caller, whose next peek / question fills it in; only repeated incomplete replies, i.e. stuck, make the caller tell the owner
    if status == "approval":
        out["note"] = "Muse 要调工具在等允许;muse.chat 不点,调用方核对后经 muse.approve 点(⛔ 不点始终允许)"
    return out


IMAGE_MARGIN = 100        # our text's top edge must be at least this far from the screen top for images above the text (even half-visible) to be in the dump


def _recount(phone: Phone, text: str, sleep, want: int) -> int:
    """Count images when the image bubble was pushed off screen by the reply: scroll to the bottom first, then search upward — the first same-text bubble from the bottom is the newest
    (everything below it is newer and already passed). If its text top is far enough from the screen top (images sit above the text; half-visible still yields nodes) count it; if too high, scroll back one third of a screen
    (it only moves down, still the last same-text bubble on screen) and count once more, then stop — never keep scrolling: too far and the newest one leaves the bottom, and an older same-text bubble would be counted.
    Undercounting = verify fails = unknown (the safe direction)."""
    last = None
    for _ in range(SCROLL_MAX):               # to the bottom
        s = _screen(phone, sleep)
        if not s.chat or s.sig == last:
            break
        last = s.sig
        lo, hi = _lane(s)
        phone.swipe(540, hi, 540, lo)
        sleep(1.5)
    nudged = False
    for _ in range(SCROLL_MAX):
        s = _screen(phone, sleep)
        if not s.chat:
            return 0
        lo, hi = _lane(s)
        mine = [m for m in s.msgs if m.role == "user" and norm(m.text) == norm(text)]
        if mine and (mine[-1].y >= IMAGE_MARGIN or nudged):
            return mine[-1].images if mine[-1].y >= IMAGE_MARGIN else 0
        if mine:                              # the newest one's text just appeared at the top: scroll back one small step
            nudged = True
            phone.swipe(540, lo, 540, lo + (hi - lo) // 3)
        else:
            phone.swipe(540, lo, 540, hi)
        sleep(1.5)
    return 0


SCROLL_MAX = 15
CHAT_TOP = 470            # only below the top bar (large Muse avatar + name, to y≈445) can be swiped: starting at y=350 nothing moves


def _lane(s: Screen) -> tuple[int, int]:
    """Vertical swipe range: below the top bar to above the input box. With the keyboard up the input box moves up (measured y≈985 -> only half a screen),
    so fixed coordinates would swipe on the input box / keyboard and not scroll; never press BACK to hide the keyboard (with no keyboard, BACK exits the chat)."""
    lo = CHAT_TOP
    hi = (s.input_xy[1] - 130) if s.input_xy else 850
    return lo, max(hi, lo + 200)


def _collect(phone: Phone, text: str, sleep) -> tuple[list[str], bool, list[str], bool]:
    """uiautomator only returns on-screen nodes, so long replies are read by scrolling. Scroll up until our message is on screen, then down screen by screen to the bottom, stitching by overlap
    (after reopening the app the viewport rests at our message and the second half of the reply is off screen; reading one screen would miss it).
    -> (paragraphs, truncated?, tappable options, our message found?; if not found, paragraphs are all Muse paragraphs on screen — never treat them as the reply to ours)."""
    s = _screen(phone, sleep)
    lo, hi = _lane(s)
    mine, paras = reply_after(s, text)
    chips: list[str] = []

    def keep(sc: Screen) -> None:
        chips.extend(c for c in chips_after(sc, text) if c not in chips)
    for _ in range(SCROLL_MAX):               # first look only for the start: scroll until our message appears
        if mine:
            break
        phone.swipe(540, lo, 540, hi)
        sleep(1.5)
        s = _screen(phone, sleep)
        mine, paras = reply_after(s, text)
    if not mine:
        return paras, True, chips, False
    keep(s)
    if next_user_shown(s, text):              # our message and the next user message on the same screen: the whole reply is visible
        return paras, False, chips, True
    acc, last, gap = paras, s.sig, False      # then stitch screen by screen from the start to the bottom
    prev = s
    for _ in range(SCROLL_MAX):
        phone.swipe(540, hi, 540, lo)
        sleep(1.5)
        s = _screen(phone, sleep)
        if not s.chat:                        # unreadable: two equal empty sigs would masquerade as "at the bottom"
            return acc, True, chips, True
        if s.sig == last:                     # text and coordinates unchanged = can't scroll = bottom
            return acc, gap, chips, True
        run, passed, state = scrolled_down(prev, s)
        if state == "doubt":                  # can't tell ours from an identical next message: stop and record truncation, never stitch
            return acc, True, chips, True
        chips.extend(c for m in run for c in m.chips if c not in chips)
        had = bool(acc)
        acc, ok = stitch(acc, [t for m in run for t in m.texts])
        if state == "gone" and not (run and had):   # ours is off screen and one side has no paragraphs to compare: can't tell whether paragraphs (incl. the reply's start) were missed
            ok = False                              # undecidable -> record a gap
        gap, last, prev = gap or not ok, s.sig, s
        if passed:                            # reply ends at the next user message: scrolling further pushes it off the top, and Muse paragraphs from the top belong to
            return acc, gap, chips, True      # something else (items sharing a conversation would grab the wrong link)
    return acc, True, chips, True


def verify(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read back the NAS archive: this request_id has the gideon message (text matches) and the Muse message."""
    rows = _archive(ctx).get(ctx.request_id)
    mine = [r for r in rows if r["role"] == "gideon"]
    muse = [r for r in rows if r["role"] == "muse"]
    ok = bool(mine) and mine[0]["body"] == result.get("sent") and bool(muse)
    detail = {"archived_roles": [r["role"] for r in rows], "reply_status": muse[0]["status"] if muse else None}
    if str(params.get("album") or "").strip():   # sent with images (same criterion as check_album): the bubble must read back exactly this many images
        want = params.get("photos") or result.get("photos_sent")
        seen = result.get("photos_seen")
        ok = ok and bool(want) and result.get("photos_sent") == want and seen == want
        detail.update(photos_sent=result.get("photos_sent"), photos_seen=seen)
    return ok, detail


# ---------------- read-only: see what Muse said after a given message (used to wait for the link after publishing) ----------------

def peek(sent: str, ctx) -> dict:
    """No typing, no button taps; only read Muse's paragraphs after Gideon's message `sent` (Muse waits for the owner to tap "allow publish" on the phone and only then returns the link).
    Same phone gates as chat: check-in windows / device.lock leave the phone alone (BeforeEffectError); screen off when done.
    -> {"found": our message found?, "status": done / streaming / approval, "reply", "truncated", "suggestions", "approvals"}."""
    busy = (getattr(ctx, "muse_busy", None) or checkin_busy)(ctx.now())
    if busy:
        raise PhoneBusy(f"{busy}前后不动手机,这次没看 Muse")
    sleep = getattr(ctx, "muse_sleep", None) or time.sleep
    with getattr(ctx, "muse_lock", None) or DeviceLock():
        phone = getattr(ctx, "muse_phone", None) or AdbPhone(ctx)
        try:
            phone.wake()
            phone.open()
            s = Screen()
            for _ in range(max(1, OPEN_WAIT // POLL)):
                sleep(POLL)
                s = parse(phone.dump())
                if s.chat and (s.input_xy or s.approvals):
                    break
            if s.chat and s.approvals:
                # The approval sheet covers the chat (bubbles missing from the dump → own message not found): return approval on the first screen, ⛔ no scrolling in _collect
                # to find it — dragging down scrolls the sheet and may dismiss the bottom sheet, so Alex would not know to tap it
                mine, paras = reply_after(s, sent)
                out = {"found": mine, "status": "approval", "reply": "\n".join(paras) if mine else "",
                       "truncated": True, "suggestions": chips_after(s, sent) if mine else [], "approvals": s.approvals}
            elif not s.chat:
                raise BeforeEffectError("Meta AI App 没出现 Muse 聊天界面,这次没读到")
            elif s.streaming:
                out = {"found": reply_after(s, sent)[0], "status": "streaming", "reply": "", "truncated": True,
                       "suggestions": [], "approvals": s.approvals}
            else:
                paras, truncated, chips, found = _collect(phone, sent, sleep)
                last = _screen(phone, sleep)
                out = {"found": found, "status": "approval" if last.approvals else "done",
                       "reply": "\n".join(paras) if found else "", "truncated": truncated, "suggestions": chips,
                       "approvals": last.approvals}
        finally:
            ok = _finish(phone, ctx)
        out["screen_off"] = ok
        return out
