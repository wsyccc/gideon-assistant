# -*- coding: utf-8 -*-
"""Self-heal when the Muse chat page is blocked by a Meta AI feature-intro / onboarding popup (first hook of the program-wide model fallback).

Observed: a listing review sent to Muse twice reported "Muse won't open"; in fact Meta AI showed a "voice chat is here" popup ("你的Muse现在可以讲话了",
buttons "与Muse对话 / 以后再说" = "talk to Muse / later") covering the chat page. Order of handling (design decision: code -> Qwen thinking -> Codex -> agy -> Claude;
only button names are hard-coded):

1. **Code tier** (`known_dismiss`): no chat input box on screen, not a login page / approval sheet, and Meta AI's own safe buttons include
   "以后再说 / Not now / Maybe later / 跳过 / 关闭…" (`DISMISS`) -> tap it, then re-read the chat page.
2. **Model tiers** (`heal`): code can't recognize it -> call `runner.run_agent(task, chain=(this tier,))` one tier at a time (`LADDER`),
   passing the on-screen text (never chat-bubble text) and a **code-filtered** list of safe buttons; the model may only answer "tap #n" or "tap none".
   After tapping, code reads back: only a visible chat input box counts as healed, recording which tier healed it; otherwise move to the next tier (on the new screen).
3. All fail -> the caller notifies the owner as before, but with the popup title verbatim + screenshot (`snapshot` keeps xml / png for future replay).

The safe-button list (`candidates`) is decided by code; the model can't pick outside it: only buttons of Meta AI itself (com.facebook.aura);
excluding the chat page's own controls (hatch-* / attachments / voice input), Muse tool "Allow / Deny", and any enable-feature / send-message /
pay / delete / login / share buttons (`FORBIDDEN`, e.g. "与Muse对话"). Design: docs/design/muse-popup.md.

Button-word lists match the Chinese (and English) app UI; the model prompt is Chinese because it quotes Chinese screen text;
notes are relayed to the owner. All are Chinese by design.
"""
from __future__ import annotations

import hashlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from ..agents.modelprefs import Chain, effective

PKG = "com.facebook.aura"

#: "Decline / later" buttons recognized by the code tier (whole-string match after trimming punctuation and whitespace)
DISMISS = re.compile(r"(以后再说|稍后再说|以后|稍后|暂不|暂不需要|暂时不用|不用了|不了|不用，?谢谢|不，?谢谢|跳过|关闭|"
                     r"稍后提醒|以后提醒|明天提醒|"
                     r"not now|maybe later|later|skip|skip for now|no,? thanks|dismiss|close|not interested|"
                     r"remind me (later|tomorrow))", re.I)
#: Enable-feature / send external message / pay / delete / discard / exit / login / authorize buttons: never candidates, the model can't pick them (substring match, block generously)
FORBIDDEN = re.compile(r"对话|讲话|说话|语音|通话|开启|打开|启用|试试|试用|立即|开始|继续|同意|接受|允许|批准|订阅|购买|"
                       r"支付|付款|升级|发送|发布|删除|移除|清除|清空|放弃|丢弃|重置|退出|离开|举报|屏蔽|分享|邀请|连接|"
                       r"登录|确认|确定|设置|下一步|开通|激活|授权|授予|绑定|关联|安装|下载|领取|兑换|注册|创建|添加|报名|"
                       r"加入|使用|体验|查看|了解|看看|去看|"
                       r"turn on|enable|\btry\b|start|continue|agree|accept|allow|approve|subscribe|buy|pay|upgrade|"
                       r"send|post|publish|delete|remove|discard|clear|erase|reset|leave|exit|quit|report|block|"
                       r"share|invite|connect|log ?in|log ?out|sign|confirm|\byes\b|\bok(ay)?\b|join|"
                       r"\bopen\b|\bnext\b|setting|talk|\bchat\b|voice|\bcall\b|activat|grant|authori|permi|"
                       r"\blink\b|install|download|\bget\b|claim|redeem|regist|creat|\badd\b|set ?up|\buse\b|"
                       r"\blet'?s\b|\bgo\b|learn|\bview\b|\bsee\b|explore|\bsure\b", re.I)
#: Any on-screen text with these = possibly a confirm-delete / discard / exit dialog: never auto-tap anything on that screen (not even "cancel / close"; to the owner)
DANGER = re.compile(r"删除|移除|清除|清空|放弃|丢弃|重置|退出|注销|举报|屏蔽|付款|支付|"
                    r"delete|remove|discard|clear|erase|reset|log ?out|sign ?out|report|block|pay(ment)?\b|purchase", re.I)
#: The chat page's own controls (not the popup's; "Muse" = the top-bar avatar area, from a real dump)
CHROME = re.compile(r"^(添加附件|add attachments?|attach(ments?)?|发消息|聊天|动态|点子|目标|资源库|muse)$", re.I)
TRIM = " \t\r\n.。!！?？,，:：·…\"'“”‘’()（）[]【】<>"

#: Steady-state model fallback escalation order (past the Claude priority window): Qwen → Codex → agy → Claude; stop at the first tier whose tap reads back as healed
LADDER = Chain(("qwen", "codex", "agy", "claude"), "default")     # order follows the "default" tier (as edited online, if it was)


def active_ladder(now: float | None = None) -> tuple[str, ...]:
    """Model ladder for popup healing: as edited if "default" was edited; otherwise Claude precedes agy inside the Claude priority window (qwen → codex → claude → agy), restored after month end."""
    return effective(LADDER, now)
MODEL_TIMEOUT_S = 120
MAX_TEXTS = 40                     # max number of on-screen text lines given to the model
SNAP_KEEP = 20                     # snapshots kept (xml + png each); oldest deleted beyond this


@dataclass
class Button:
    label: str
    xy: tuple[int, int]


@dataclass
class Popup:
    """Popup-related things on one screen (pure parse result)."""
    texts: list[str] = field(default_factory=list)       # on-screen text (excluding chat-bubble text), in document order
    buttons: list[Button] = field(default_factory=list)  # Meta AI's own tappable buttons with text (incl. forbidden ones; excluding chat-page hatch-* controls)
    title: str = ""
    descs: list[str] = field(default_factory=list)       # on-screen content-desc (excluding chat bubbles): a title may live only here
    foreign: bool = False                                 # nodes from other apps / the system on screen (lock screen, permission dialog, another foreground app)

    @property
    def danger(self) -> bool:
        """The screen contains delete / discard / exit / pay words (DANGER, in text or content-desc): auto-tap nothing."""
        return any(DANGER.search(t) for t in self.texts + self.descs + [b.label for b in self.buttons])

    @property
    def sig(self) -> tuple:
        """Fingerprint of this screen (text + button labels and positions): compared once before tapping after the model thinks; changed screen -> no tap."""
        return tuple(self.texts), tuple(self.descs), tuple((b.label, b.xy) for b in self.buttons)

    @property
    def safe(self) -> list[Button]:
        """Auto-tappable buttons; danger words on screen / nodes from other apps or the system mixed in (lock screen, permission dialog) -> none at all."""
        return [] if self.danger or self.foreign else candidates(self.buttons)


def _center(b: str) -> tuple[int, int] | None:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def _label(n) -> str:
    """Text of a tappable node: its own + descendants' text / content-desc (button text sits on non-tappable children).
    If descendants contain other tappable nodes or more than one distinct text, it isn't a single button (tapping its center might hit something else): return empty."""
    if any(d is not n and d.get("clickable") == "true" for d in n.iter("node")):
        return ""
    found = {t for d in n.iter("node") for t in ((d.get("text") or "").strip(), (d.get("content-desc") or "").strip()) if t}
    return found.pop() if len(found) == 1 else ""


def _ours(n) -> bool:
    """Meta AI's own nodes: every node in a real dump carries package; system dialogs / other apps are never touched."""
    return n.get("package") in (None, PKG)


def parse(xml: str) -> Popup:
    p = Popup()
    try:
        root = ET.fromstring(xml[xml.find("<"):xml.rfind(">") + 1] if "<" in (xml or "") else "")
    except ET.ParseError:
        return p
    in_msg = {d for m in root.iter("node") if m.get("resource-id", "").startswith(
        ("hatch-message-user", "hatch-message-assistant")) for d in m.iter("node")}
    in_hatch = {d for m in root.iter("node") if m.get("resource-id", "").startswith("hatch-")
                and m.get("resource-id") != "hatch-chat-view" for d in m.iter("node")}
    labels = set()
    for n in root.iter("node"):
        # Outer tappable containers wrapping chat bubbles / chat-page controls don't count either: their "text" would include bubble text (never sent to a model) or chat controls
        if (_ours(n) and n.get("clickable") == "true"
                and not any(d in in_hatch or d in in_msg for d in n.iter("node"))):
            lab, xy = _label(n), _center(n.get("bounds", ""))
            if lab and xy:
                p.buttons.append(Button(lab, xy))
                labels.add(lab)
    p.texts = [t for n in root.iter("node") if n not in in_msg and _ours(n) and (t := (n.get("text") or "").strip())]
    p.descs = [t for n in root.iter("node") if n not in in_msg and _ours(n)
               and (t := (n.get("content-desc") or "").strip())]
    # Title: look for text first, then content-desc (some popup titles live only in the accessibility description)
    p.title = next((t for t in p.texts + p.descs if t not in labels and len(_plain(t)) >= 2 and not CHROME.match(t)), "")
    p.foreign = any(n.get("package") not in (None, PKG) for n in root.iter("node"))
    return p


def mask(t: str) -> str:
    """Mask digit runs / emails before sending to the cloud (verification codes, phones, accounts stay on the phone): scrub_for_cloud only handles credential shapes."""
    t = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<邮箱>", t)
    return re.sub(r"\d[\d\s().-]{2,}\d|\d{3,}", "<数字>", t)


def plain(label: str) -> str:
    """Button text with leading/trailing punctuation and whitespace removed (for comparison / audit)."""
    return (label or "").strip(TRIM)


_plain = plain


def candidates(buttons: list[Button]) -> list[Button]:
    """Buttons the model may choose (filtered by code): no enable-feature / send / authorize / delete buttons, chat-page controls, or Muse approval "Allow / Deny"."""
    from .musechat import APPROVAL_WORDS
    return [b for b in buttons if (lab := _plain(b.label)) and len(lab) <= 30 and not FORBIDDEN.search(lab)
            and not CHROME.match(lab) and not APPROVAL_WORDS.match(lab)]


def known_dismiss(p: Popup) -> Button | None:
    """Code tier: the safe button whose whole text is "以后再说 / Not now…"."""
    return next((b for b in p.safe if DISMISS.fullmatch(_plain(b.label))), None)


# ---------------- model tiers ----------------

PROMPT = """你在帮 Gideon 操作 Android 手机上的 Meta AI App。目标:回到和 Muse 的聊天页(能看到输入框)。
现在聊天页被一个弹窗 / 引导页挡住了。下面是屏上的文字(按出现顺序)和代码筛过的可点按钮。

只能做一件事:点一个拒绝 / 以后再说 / 关闭 / 跳过 / 知道了意思的按钮,让弹窗消失;⛔ 点开启功能、开始对话、
同意授权、发送、付款、删除类按钮(清单里已去掉,别猜坐标)。没有合适的就选 none。

屏上文字:
{texts}

可点按钮(编号: 字):
{buttons}
{tried}
只回一个 JSON 对象:{{"action": "tap" 或 "none", "index": 按钮编号(action=tap 时), "why": "一句话理由"}}"""


def options(p: Popup, tried) -> list[Button]:
    """Options for this tier: the safe list minus buttons already tapped this time (incl. by the code tier; tiers never tap the same one repeatedly)."""
    done = set(tried)
    return [b for b in p.safe if _plain(b.label) not in done]


def build_prompt(p: Popup, tried: list[str]) -> str:
    texts = "\n".join(f"- {mask(t[:120])}" for t in p.texts[:MAX_TEXTS]) or "(没读到文字)"
    btns = "\n".join(f"{i}: {mask(b.label[:40])}" for i, b in enumerate(options(p, tried))) or "(没有)"
    note = ("\n之前点过、没让聊天页回来的:" + "、".join(tried) + "\n") if tried else ""
    return PROMPT.format(texts=texts, buttons=btns, tried=note)


def check_choice(data, safe: list[Button]) -> tuple[Button | None, str]:
    """Model's JSON reply -> button to tap (code re-checks it is in the safe list given) / reason for not tapping."""
    if not isinstance(data, dict):
        return None, "回的不是 JSON 对象"
    act = str(data.get("action", "")).strip().lower()
    if act == "none":
        return None, "模型说没有能安全点的"
    if act != "tap":
        return None, f"action={act[:20]!r} 不认"
    idx = data.get("index")
    if isinstance(idx, bool) or not isinstance(idx, (int, str)) or not re.fullmatch(r"[0-9]{1,3}", str(idx).strip()):
        return None, "index 不是编号"          # ASCII digits only: "²" passes isdigit but int() raises
    i = int(str(idx).strip())
    if not 0 <= i < len(safe):
        return None, f"index {i} 不在清单里"
    return safe[i], ""


@dataclass
class HealResult:
    healed: str = ""                   # tier that healed + button tapped, e.g. "qwen:Not now"; not healed = ""
    notes: list[str] = field(default_factory=list)
    xml: str = ""                      # last screen


def heal(phone, xml: str, sleep, ctx, ready, guard, tried=(), *, now: float | None = None) -> HealResult:
    """Model fallback, one tier at a time. ready(phone, sleep) -> (chat page back?, new xml); guard(xml) -> whether this screen is still a blocking popup
    (no input box, not login / approval / picker / generating). tried = button labels already tapped by the code tier (removed from the list).
    Each tier starts by re-reading the screen (the popup may have left meanwhile); at most one tap per tier; healed only when the chat page reads back.
    The screen may change while the model thinks (lock screen / popup left / another screen): re-read before tapping and tap only if the fingerprint is unchanged and it is still a popup."""
    from ..agents.high import scrub_for_cloud
    from ..agents.runner import AgentTask
    run_agent_fn = getattr(ctx, "muse_agent", None)
    if run_agent_fn is None:
        from ..agents.runner import run_agent as run_agent_fn
    out, tried, qwen_out = HealResult(xml=xml), [plain(t) for t in tried], ""
    for k, name in enumerate(active_ladder(now)):
        if k:
            out.xml = phone.dump() or out.xml
        p = parse(out.xml)
        if not guard(out.xml):
            out.notes.append("屏上已不是挡路的弹窗(聊天页回来了 / 登录页 / 审批单 / 生成中…),不再点")
            break
        opts = options(p, tried)
        if not opts:
            out.notes.append("屏上没有能安全点的按钮" + ("(有删除 / 放弃类字眼)" if p.danger else
                                                    "(混着别的 App / 系统界面)" if p.foreign else ""))
            break
        prompt = scrub_for_cloud(build_prompt(p, tried))
        # consults=0: this ladder already escalates tier by tier; a local tier consulting the cloud would skip tiers; web only for agy (it refuses work without web)
        task = AgentTask(name="muse-popup", prompt=prompt, expect="json", required_keys=("action",), tools="none",
                         timeout_sec=MODEL_TIMEOUT_S, priority="interactive", consults=0, web=name == "agy",
                         max_claude_attempts=2)
        try:
            res = run_agent_fn(task, chain=(name,))
        except Exception as e:                # a tier crashed: move to the next; never interrupt the owner-notification fallback
            out.notes.append(f"{name}:{type(e).__name__}")
            continue
        if not res.ok:
            out.notes.append(f"{name}:{res.summary()}"[:120])
            continue
        if name == "qwen":
            qwen_out = res.text
        btn, why = check_choice(res.data, opts)
        if btn is None:
            out.notes.append(f"{name}:{why}")
            continue
        fresh = phone.dump()                  # re-read before tapping: the model thought for tens of seconds and the screen may have changed (tap only if the fingerprint matches)
        if not guard(fresh) or parse(fresh).sig != p.sig or btn not in options(parse(fresh), tried):
            out.xml = fresh or out.xml
            out.notes.append(f"{name}:选好「{_plain(btn.label)}」时屏已变,没点")
            continue
        phone.tap(*btn.xy)
        ok, out.xml = ready(phone, sleep)
        if ok:
            out.healed = f"{name}:{_plain(btn.label)}"
            if name != "qwen":
                _mistake(prompt, qwen_out, res.text, out.healed)
            return out
        tried.append(_plain(btn.label))
        out.notes.append(f"{name}:点了「{_plain(btn.label)}」聊天页没回来")
    return out


def _mistake(prompt: str, qwen_out: str, answer: str, healed: str) -> None:
    """Local Qwen failed and a cloud tier healed it: log the sample to the mistake notebook (side path; errors don't affect the main flow)."""
    try:
        from ..agents import mistakebook as MB
        if MB.enabled():
            MB.safe_record(signal=MB.SIGNAL_EXIT_GATE, source="muse-popup", messages=[{"role": "user", "content": prompt}],
                           qwen_output=qwen_out, final_answer=answer, reason=f"muse 弹窗 qwen 没修好 → {healed}",
                           meta={"task": "muse-popup", "healed": healed})
    except Exception:                         # side path: a failed notebook write doesn't affect the main flow
        pass


# ---------------- snapshots (screenshot for the owner + real samples for future replay) ----------------

def snap_dir() -> Path:
    """Snapshot directory: <Gideon state dir>/muse/popups (GIDEON_STATE_DIR first; tests pin it to a temp dir)."""
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "muse" / "popups"


def snapshot(phone, xml: str, rid: str, where: Path | None = None, shoot: bool = True) -> Path | None:
    """Save this screen's xml and screenshot (0600); -> screenshot path (no screenshot / shoot=False = None). Never raises: a failed snapshot must not mask the original error.
    shoot=False: xml only, no screenshot (login page / photo picker / other apps: screenshots would show accounts, albums and other private things; caller decides)."""
    d = where or snap_dir()
    # Sanitized ids can collide (rq/a vs rq_a): suffix a hash of the original id so each keeps its own snapshot
    name = (re.sub(r"[^\w.-]", "_", rid)[:60] or "x") + "-" + hashlib.sha1(rid.encode()).hexdigest()[:8]
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        if xml:
            _write(d / f"{name}.xml", xml.encode("utf-8"))
        png = d / f"{name}.png"
        shot = getattr(phone, "screenshot", None) if shoot else None
        got = shot(png) if shot else False
        if png.exists():
            os.chmod(png, 0o600)          # adb pull creates files per umask: screenshots may contain private things, tighten
        _prune(d)
        return png if got and png.exists() and png.stat().st_size > 0 else None
    except Exception:                         # a failed snapshot must not mask the original "won't open"
        return None


def _write(p: Path, data: bytes) -> None:
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _prune(d: Path) -> None:
    files = sorted((f for f in d.iterdir() if f.suffix in (".xml", ".png")), key=lambda f: f.stat().st_mtime)
    for f in files[:max(0, len(files) - 2 * SNAP_KEEP)]:
        f.unlink(missing_ok=True)


def describe(p: Popup) -> str:
    """One line for the owner: the popup title verbatim + buttons."""
    bits = []
    if p.title:
        bits.append(f"屏上写着「{p.title[:60]}」")
    if p.buttons:
        bits.append("按钮:" + " / ".join(f"「{b.label[:20]}」" for b in p.buttons[:5]))
    return ",".join(bits)
