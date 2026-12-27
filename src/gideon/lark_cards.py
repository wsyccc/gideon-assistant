# -*- coding: utf-8 -*-
"""Lark card construction for every push type: notification category + existing body format -> card JSON 2.0; callers
and models never write card JSON.

Data flow: `notifyfeishu.deliver` -> `card_for` picks a layout by category -> `Feishu.send_card`; rejection falls back
to text (`compose`). Bodies follow a fixed "label: content" format; this only parses them deterministically, and
anything unrecognised falls back to the generic card (coloured title bar + body + folded evidence).

Layouts: school (Klasso / EXS: colour by class, bullets, deadline tag, images) · mail (Gmail: from, highlights, to-do) ·
dispatch (item id + human title + result tag) · severity (network patrol / vulnerabilities: severity tag + folded
evidence) · brief (Wi-Fi channel change / check-in: short rich text) · notice (generic).
`timetable_md` (today / tomorrow -> timetable) and `backlog_md` (backlog -> grouped tables) emit Markdown that
lark_render turns into card tables.
Body / evidence are never truncated: `notifyfeishu.deliver` splits first; the first card gets `mark_more`, continuation
cards `mark_part`.

All Chinese strings in this module are card labels / tags shown to the family, or regexes over Chinese push bodies
(Chinese by design).
"""
from __future__ import annotations

import hashlib
import re

TITLE_MAX = 60              # chars the card title bar can hold; longer titles go whole into the first body line (never cut)
_COLORS = ["blue", "turquoise", "green", "purple", "carmine", "wathet", "indigo", "violet"]
_KV = re.compile(r"^\s*([^\s:：·•\-*]{1,8})\s*[::]\s*(.*)$")
_BULLET = re.compile(r"^\s*(?:[·•\-*])\s*(.*)$")

SEVERITY = {"critical": ("严重", "red"), "high": ("高危", "orange"), "low": ("提醒", "grey")}
RESULT_TAG = [(re.compile(r"没验证过|未验证|没验过"), ("未验证", "orange")),
              (re.compile(r"卡住|被拦|blocked|没推|失败|不通过"), ("要你看", "red")),
              (re.compile(r"完成|已验证|verified|通过"), ("已完成", "green")),
              (re.compile(r"自愈|恢复"), ("已恢复", "green"))]


def tag(text: str, color: str = "blue") -> str:
    return f"<text_tag color='{color}'>{text}</text_tag>"


def md(content: str) -> dict:
    return {"tag": "markdown", "content": content or " "}


# Collapsible panels are expanded when they fit (design decision: if the card can hold it, show it all - no extra tap):
# content up to this many chars is expanded by default, longer is collapsed. Applies to evidence / details panels too.
FOLD_CHARS = 1500


def panel(title: str, content: str, expanded: bool | None = None) -> dict:
    """expanded=None (default) = expanded if it fits (<= FOLD_CHARS chars), collapsed if too long; explicit True / False is obeyed."""
    if expanded is None:
        expanded = len(content or "") <= FOLD_CHARS
    return {"tag": "collapsible_panel", "expanded": expanded, "header": {"title": {"tag": "plain_text", "content": title}},
            "elements": [md(content)]}


def img(key: str, alt: str = "") -> dict:
    return {"tag": "img", "img_key": key, "alt": {"tag": "plain_text", "content": alt[:60] or "图"}}


def card(title: str, template: str, els: list[dict], subtitle: str = "") -> dict:
    if len(title) > TITLE_MAX:                         # title too long: bar shows the start, the full sentence goes into the first body line
        els = [md(f"**{title}**"), *els]
        title = title[:TITLE_MAX - 1] + "…"
    hdr = {"title": {"tag": "plain_text", "content": title}, "template": template}
    if subtitle:
        hdr["subtitle"] = {"tag": "plain_text", "content": subtitle[:60]}
    return {"schema": "2.0", "config": {"wide_screen_mode": True}, "header": hdr, "body": {"elements": els or [md(" ")]}}


def parse_body(body: str) -> dict:
    """Body -> {"kv": {label: content (multi-line merged)}, "lines": unlabelled lines}. Indented "· " lines after a label belong to it."""
    kv: dict[str, str] = {}
    lines: list[str] = []
    cur = ""
    for ln in (body or "").split("\n"):
        if not ln.strip():
            continue
        b = _BULLET.match(ln)
        if b and cur:
            kv[cur] += "\n· " + b.group(1)
            continue
        m = _KV.match(ln)
        if m and not b and not ln.lstrip().startswith("http"):
            cur = m.group(1)
            kv[cur] = (kv[cur] + "\n" if cur in kv else "") + m.group(2).strip()
            continue
        cur = ""
        lines.append(ln.strip())
    return {"kv": {k: v.strip() for k, v in kv.items()}, "lines": lines}


PLAIN_KEYS = ("结论", "发生了什么", "要你做什么", "细节")
_NOTHING = re.compile(r"^[\s·•\-*]*(?:不用你做|不用做什么|不用做|无需(?:你)?(?:做|处理))[。.!!\s]*$")


def is_nothing(todo: str) -> bool:
    return bool(_NOTHING.match(todo or ""))


def plain_els(kv: dict, used: set) -> tuple[list[dict], bool]:
    """The four plain-language sections -> (elements, whether action is needed)."""
    els: list[dict] = []
    need = False
    if kv.get("结论"):
        used.add("结论")
        els.append(md("**" + kv["结论"] + "**"))
    if kv.get("发生了什么"):
        used.add("发生了什么")
        els.append(md("**发生了什么**\n" + kv["发生了什么"]))
    todo = kv.get("要你做什么", "").strip()
    if todo:
        used.add("要你做什么")
        if is_nothing(todo):
            els.append(md(tag("不用做什么", "green")))
        else:
            need = True
            els.append(md("**🙋 要你做什么**\n" + _bullets(todo)))
    if kv.get("细节"):
        used.add("细节")
        els.append(panel("细节", kv["细节"], expanded=True))
    return els, need


def leftover(kv: dict, used: set) -> list[dict]:
    """Labels without a layout are rendered as-is, nothing dropped."""
    return [md(f"**{k}** {v}") for k, v in kv.items() if k not in used and v]


_URL = re.compile(r"https?://[^\s<>\"'\[\]{}\u3000-\u9fff\uff00-\uffef]+")   # CJK / full-width chars end a URL; ASCII parentheses are part of it (reset(v2))


def _bullets(text: str) -> str:
    """Split items on newlines / semicolons; semicolons inside URLs (query strings) do not split (sign-up / payment links were cut before)."""
    urls: list[str] = []
    def keep(m):                                       # trailing punctuation after a URL (sentence-final semicolon) still splits
        core = m.group(0).rstrip(".,;:!?")
        urls.append(core)
        return f"\x00{len(urls) - 1}\x00" + m.group(0)[len(core):]
    masked = _URL.sub(keep, text or "")
    items = [re.sub(r"\x00(\d+)\x00", lambda m: urls[int(m.group(1))], x).strip(" ·•-")
             for x in re.split(r"[\n;;]", masked) if x.strip(" ·•-")]
    return "\n".join(f"• {x}" for x in items)


def _color_for(key: str) -> str:
    return _COLORS[int(hashlib.sha256(key.encode()).hexdigest(), 16) % len(_COLORS)]


def _evidence(ev: str) -> list[dict]:
    return [panel("证据", ev)] if ev else []


def _footer(service: str) -> list[dict]:
    src = f"来源 {service} · " if service else ""
    return [md(f"<font color='grey'>{src}在本条消息的话题里回复,我会接着办</font>")]


def _images(keys) -> list[dict]:
    out: list[dict] = []
    for k, cap in keys:
        out += [img(k, cap), md(f"<font color='grey'>{cap}</font>")] if cap else [img(k)]
    return out


# ---------------------------------------------------------------- layouts

def school_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    """Klasso / EXS: titles look like "Klasso·<class notice>:xxx" -> the colour bar is chosen by the channel / class prefix."""
    head, rest = "", title
    for sep in (":", "："):
        if sep in title:
            head, _, rest = title.partition(sep)
            break
    p = parse_body(body)
    kv = p["kv"]
    els: list[dict] = []
    tags = []
    if kv.get("截止"):
        tags.append(tag("截止 " + kv["截止"], "red"))
    n = re.search(r"共\s*(\d+)\s*条", body or "")
    if n:
        tags.append(tag(f"共 {n.group(1)} 条", "grey"))
    if tags:
        els.append(md(" ".join(tags)))
    summary = "\n".join(ln for ln in p["lines"] if not re.fullmatch(r"\(共\s*\d+\s*条\)", ln))
    if summary:
        els.append(md(summary))
    used = {"截止"}
    pe, _ = plain_els(kv, used)
    els += pe
    if kv.get("要做"):
        used.add("要做")
        els.append(md("**要做**\n" + _bullets(kv["要做"])))
    if kv.get("已加日历"):                                   # school family days written to the calendar automatically
        used.add("已加日历")
        els.append(md("**📅 已加日历**\n" + kv["已加日历"]))
    if kv.get("可加日历"):
        used.add("可加日历")
        els.append(md("**📅 可加日历**\n" + kv["可加日历"]))
    els += leftover(kv, used)
    els += _images(images)
    els += _evidence(evidence)
    els += _footer(service)
    return card((rest or title).strip(), _color_for(head or service or "school"), els, subtitle=head)


def mail_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    p = parse_body(body)
    kv = p["kv"]
    els: list[dict] = []
    used = {"来自"}
    if kv.get("来自"):
        els.append(md(f"**来自** {kv['来自']}"))
    summary = "\n".join(p["lines"])
    if summary:
        els.append(md(summary))
    pe, need = plain_els(kv, used)
    els += pe
    used.add("重点")
    if kv.get("重点"):
        els.append(md("**重点**\n" + _bullets(kv["重点"])))
    used.add("截止")
    if kv.get("截止"):
        els.append(md(tag("截止 " + kv["截止"], "red")))
    todo = kv.get("要你做", "").strip()
    used.add("要你做")
    if todo and not is_nothing(todo):
        need = True
        els.append(md("**🙋 要你做**\n" + _bullets(todo)))
    elif todo:
        els.append(md(tag("不用做什么", "green")))
    used.add("回信草稿")
    if kv.get("回信草稿"):
        els.append(panel("回信草稿", kv["回信草稿"], expanded=True))
    for k in ("链接", "建议加日历", "已加日历"):
        used.add(k)
        if kv.get(k):
            els.append(md(f"**{k}** {kv[k]}"))
    els += leftover(kv, used)
    els += _images(images)
    els += _evidence(evidence)
    els += _footer(service)
    return card(title, "orange" if need else "wathet", els, subtitle="Gmail")


def _result_tag(text: str) -> tuple[str, str]:
    for rx, t in RESULT_TAG:
        if rx.search(text):
            return t
    return ("通知", "blue")


_HOUSEKEEP = re.compile(r"[((]?\s*⚠?\s*(?:审查欠账|闸缺口)[^))\n]*[))]?")
_ROW = re.compile(r"^(bl-[0-9a-f]{8})\s*[「\"]([^」\"]*)[」\"]\s*(.*)$")
_PLAIN = {"green": "做完了:改动已核验并推上主线,你会看到对应的变化生效。",
          "red": "卡住了:需要你看一眼,卡点在下面。", "orange": "做完了,但有一处没验证到,建议你看一眼。"}


def clean_housekeeping(text: str) -> str:
    """Remove internal housekeeping markers (review debt / gate gap) so they never show on cards."""
    out = [_HOUSEKEEP.sub("", ln).rstrip() for ln in (text or "").split("\n")]
    return "\n".join(ln for ln in out if ln.strip())


_STATUS = re.compile(r"^(?:bl-[0-9a-f]{8}\s+)?(verified|unverified|blocked|refused|deferred)\b")
_TAIL_STATUS = (("做完了", "verified"), ("没通过核验", "unverified"), ("卡住了", "blocked"),
                ("没派出去", "refused"), ("先推迟", "deferred"))
_UNCHECKED = re.compile(r"实测[::]?\s*n/?a|未验证")


def _row_status(tail: str, ev: str) -> str:
    """Structured status: verified/blocked/refused... at the start of the evidence line (Outcome.line()); only if missing, look for fixed result phrases in the tail."""
    m = _STATUS.match(ev.strip())
    if m:
        return m.group(1)
    return next((st for w, st in _TAIL_STATUS if tail.lstrip().startswith(w)), "")


def _row_tag(tail: str, ev: str) -> tuple[str, str]:
    """The tag depends only on the status; evidence / body are display-only (a test name containing "failed" in the body was once misread as blocked)."""
    st = _row_status(tail, ev)
    if st in ("blocked", "unverified", "refused"):
        return ("卡住", "red")
    if st == "deferred":
        return ("要你看", "orange")
    if st == "verified":
        return ("要你看", "orange") if _UNCHECKED.search(ev) else ("完成", "green")
    return ("要你看", "orange") if _UNCHECKED.search(tail + ev) else ("完成", "green")


def _refused_plain(ev: str) -> str:
    detail = re.sub(r"^(?:bl-[0-9a-f]{8}\s+)?refused(?:\s*\[[^\]]*\])?[::]?\s*", "", ev.strip())
    return "没派出去:" + (detail or "原因未记录") + "。拦它的是上面这条原因;原因解除后再派(或让 Gideon 重派)。"


def _dispatch_summary(title: str, body: str, service: str) -> dict | None:
    """Summary notification (several items): one line each (human title + grey item id + result tag) + a collapsible panel (plain result first, then evidence)."""
    rows: list[list[str]] = []
    for ln in (body or "").split("\n"):
        m = _ROW.match(ln.strip())
        if m:
            rows.append([m.group(1), m.group(2), m.group(3), ""])
        elif rows and ln.strip().startswith("证据"):
            rows[-1][3] = re.sub(r"^证据[::]\s*", "", ln.strip())
    if not rows:
        return None
    els: list[dict] = []
    colors = []
    for item, human, tail, ev in rows:
        label, color = _row_tag(tail, ev)
        colors.append(color)
        els.append(md(f"**{human or '(无标题)'}** <font color='grey'>{item}</font> {tag(label, color)}"))
        detail = clean_housekeeping(ev)
        plain = _refused_plain(detail) if _row_status(tail, ev) == "refused" else _PLAIN[color]
        els.append(panel("详情", f"{plain}\n\n{detail}" if detail else plain))
    head = "red" if "red" in colors else "orange" if "orange" in colors else "green"
    short = re.sub(r"^Gideon 派活[::]\s*", "", title).strip() or "派活结果"
    sub = f"共 {len(rows)} 单" + (f",{colors.count('green')} 单完成" if head != "green" and "green" in colors else "")
    return card(short, head, els + _footer(service), subtitle=sub)


DISPATCH_SHOWN = ("卡在", "已自动试过", "为什么停止自愈", "要你做")


def _dispatch_rest(body: str) -> tuple[list[str], list[str]]:
    """Lines of a dispatch body not laid out as fields → (other body lines, evidence lines). Lines after "证据:" (unlabelled or with other labels) count as evidence
    until a laid-out field appears again; "· " continuations under laid-out fields are already in the field."""
    extra, ev, sect = [], [], ""
    for ln in body.split("\n"):
        t = ln.strip()
        if not t:
            continue
        m = None if (_BULLET.match(ln) or t.startswith("http")) else _KV.match(ln)
        if t.startswith("证据"):
            sect = "ev"               # "证据:" / "证据文件:" / "证据见下" all count (judged by prefix, as before)
        elif m:
            k = m.group(1)
            sect = "shown" if k in DISPATCH_SHOWN else ("ev" if sect == "ev" else "other")
        elif (not _BULLET.match(ln) and sect != "ev") or not sect:
            sect = "other"            # unlabelled lines (including "· " lines at the start under no label)
        if sect == "ev":
            ev.append(t)
        elif sect == "other":
            extra.append(t)
    return extra, ev


def dispatch_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    """Dispatch notification: bl-xxxxxxxx in the title is the item id, the quoted part is the human title, the rest is tagged by result."""
    if not re.match(r"^bl-[0-9a-f]{8}", title) and (sm := _dispatch_summary(title, body, service)):
        return sm
    body, evidence = clean_housekeeping(body), clean_housekeeping(evidence)
    m = re.match(r"^(?:Gideon 派活[::]\s*)?(bl-[0-9a-f]{8})\s*[「\"]?([^」\"]*)[」\"]?\s*(.*)$", title)
    p = parse_body(body)
    kv = p["kv"]
    item, human, tail = (m.group(1), m.group(2), m.group(3)) if m else ("", title, "")
    label, color = _result_tag(tail + " " + title + " " + body.split("\n", 1)[0])
    els = [md(" ".join(x for x in (tag(label, color), tag(item, "grey") if item else "", tail) if x))]
    for k in DISPATCH_SHOWN:
        if kv.get(k):
            els.append(md(f"**{k}** {kv[k]}"))
    lines = [ln for ln in body.split("\n") if ln.strip() and not ln.strip().startswith("证据")]
    if not any(kv.get(k) for k in ("卡在", "要你做")):
        els.append(md("\n".join(lines) or " "))
        ev = evidence or "\n".join(x.strip() for x in body.split("\n") if x.strip().startswith("证据"))
    else:                     # only those fields were laid out: ⛔ do not drop the other body / evidence continuation lines
        extra, ev_rows = _dispatch_rest(body)
        if extra:
            els.append(md("\n".join(extra)))
        ev = evidence or "\n".join(ev_rows)
    els += _evidence(ev)
    els += _footer(service)
    return card(f"{item} {human}".strip() if item else title, color if label != "通知" else "blue", els, subtitle="Gideon 派活")


def severity_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    """Network patrol / vulnerabilities: severity tag (🚨 / critical -> red; ⚠️ / needs review -> orange; else reminder) + one item per line + folded evidence."""
    low = (title + body).lower()
    sev = "critical" if ("critical" in low or "🚨" in title or "严重" in title) else \
        "high" if ("high" in low or "⚠" in title or "需要复核" in body) else "low"
    label, color = SEVERITY[sev]
    lines = [ln.strip() for ln in (body or "").split("\n") if ln.strip()]
    ev_lines = [ln for ln in lines if ln.startswith(("查看", "证据", "ssh "))]
    shown = [ln for ln in lines if ln not in ev_lines]
    els = [md(tag(label, color) + (" " + tag("真风险", "red") if sev != "low" else ""))]
    els.append(md("\n".join(ln if ln.startswith(("•", "·", "-", "[")) else f"• {ln}" for ln in shown[:12]) or " "))
    if len(shown) > 12:
        els.append(md(f"<font color='grey'>另有 {len(shown) - 12} 行见证据</font>"))
    els += _evidence("\n".join(ev_lines + ([evidence] if evidence else []) + shown[12:]))
    els += _footer(service)
    return card(title, color if sev != "low" else "blue", els, subtitle="网络安全")


def brief_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    """Wi-Fi channel change, check-in results, etc.: one-line conclusion + short bullets; success green, readback mismatch orange, failure / offline red."""
    bad = bool(re.search(r"失败|⚠|不符|未完成|掉线|离线", title + body))
    ok = bool(re.search(r"完成|已换|成功|✅", title)) and not bad
    color = "red" if re.search(r"失败|掉线|离线", title) else "orange" if bad else "green" if ok else "blue"
    lines = [ln.strip() for ln in (body or "").split("\n") if ln.strip()]
    return card(title, color, [md("\n".join(lines) or " ")] + _evidence(evidence) + _footer(service))


def notice_card(title: str, body: str, *, service="", evidence="", images=()) -> dict:
    p = parse_body(body)
    kv = p["kv"]
    if any(k in kv for k in PLAIN_KEYS):          # the four plain-language sections have a fixed layout; other lines / labels follow as-is
        used: set = set()
        els, need = plain_els(kv, used)
        els = ([md("\n".join(p["lines"]))] if p["lines"] else []) + els + leftover(kv, used)
        return card(title, "orange" if need else "blue", els + _images(images) + _evidence(evidence) + _footer(service))
    return card(title, "blue", [md(body or " ")] + _images(images) + _evidence(evidence) + _footer(service))


def verbatim_card(title: str, body: str, *, service="", evidence="", images=(), template: str = "blue") -> dict:
    """Relay for shared components (`notifycat.Category.verbatim`): the body goes as is into one markdown block — command blocks / lists / links
    unchanged, ⛔ no "label: content" reflow, bullets or folding (a how-to must be readable at a glance and commands copyable)."""
    return card(title, template, [md(body or " ")] + _images(images) + _evidence(evidence) + _footer(service))


LAYOUT = {
    "klasso": school_card, "exs": school_card, "gmail": mail_card, "gmail.child": mail_card, "gmail.course": mail_card, "gmail.private": mail_card, "dispatch": dispatch_card,
    "netsec.risk": severity_card, "netsec.minor": severity_card, "swscan.risk": severity_card,
    "wifi.channel": brief_card, "checkin.ok": brief_card, "checkin.failed": brief_card, "phone.offline": brief_card,
}


def _footer_at(els: list[dict]) -> int:
    """Index of the footer (grey "reply in this thread..." text); no footer = end."""
    n = len(els)
    if n and "在本条消息的话题里回复" in str(els[-1].get("content", "")):
        return n - 1
    return n


def mark_more(c: dict, m: int) -> dict:
    """First card of a long push: add a "not finished: m more parts..." line before the footer."""
    from .lark_long import more_note
    els = c["body"]["elements"]
    els.insert(_footer_at(els), md(f"<font color='grey'>{more_note(m)}</font>"))
    return c


def mark_part(c: dict, k: int, m: int) -> dict:
    """Continuation card k of a long push: prefix the title bar with "续 k/m · " ("cont. k/m"; label first; the original title tail is cut if needed) and drop the footer (the first card has it)."""
    from .lark_long import cont_head
    hdr = c["header"]["title"]
    head = cont_head(k, m) + " "
    t = hdr["content"]
    hdr["content"] = head + (t if len(head) + len(t) <= TITLE_MAX else t[:TITLE_MAX - len(head) - 1] + "…")
    els = c["body"]["elements"]
    if _footer_at(els) < len(els):
        els.pop()
    if not els:
        els.append(md(" "))
    return c


def card_for(category: str, title: str, body: str, *, service="", evidence="", images=()) -> dict:
    """images = [(image_key, caption)]. Never raises: a layout error falls back to the generic card."""
    title, body = title or "", body or ""
    try:
        return LAYOUT.get(category, notice_card)(title, body, service=service, evidence=evidence, images=images)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):     # a layout bug must not block the notification
        return notice_card(title, body, service=service, evidence=evidence, images=images)


# ---------------------------------------------------------------- Markdown output (lark_render turns it into card tables)

def timetable_md(date_head: str, rows: list[tuple[str, str, str]], school_line: str = "", note: str = "") -> str:
    """Today / tomorrow: timetable. rows = [(time, item, place)]."""
    out = [f"## {date_head}"] + ([school_line] if school_line else [])
    if rows:
        out += ["| 时间 | 事项 | 地点 |", "| --- | --- | --- |"] + [f"| {t} | {s} | {loc} |" for t, s, loc in rows]
    else:
        out.append("家庭日历当天没有安排。")
    return "\n".join(out + ([note] if note else []))


def backlog_md(items) -> str:
    """Backlog list: grouped by status (doing / blocked / open / done), one table per group (id / priority / expert / title)."""
    order = ["doing", "blocked", "open", "done"]
    names = {"doing": "🔧 在办", "blocked": "🛑 卡住", "open": "📋 待办", "done": "✅ 已完成"}
    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(it.status, []).append(it)
    out: list[str] = []
    for st in order + [s for s in groups if s not in order]:
        rows = groups.get(st)
        if rows:
            out += [f"## {names.get(st, st)}({len(rows)})", "| 单号 | 优先级 | 专家 | 标题 |", "| --- | --- | --- | --- |"]
            out += [f"| {r.id} | {r.priority} | {r.expert} | {r.title.replace('|', '/')[:60]} |" for r in rows[:30]]
    return "\n".join(out) or "没有排期。"
