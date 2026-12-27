# -*- coding: utf-8 -*-
"""Code-built answers for the deals method KB + per-line exit-gate checks (design docs/design/deals-methods.md, "Query" and
"Exit gate").

- `render(res)`: deals.search method-KB result (lib = methods) -> one reply (three sections, <= 8 lines, one line per method
  tagged [M<n>]; drill-down gives what / conditions / steps / risks / source conversations). Elsa may send it verbatim, and
  it is the fallback when Elsa's reply fails the exit gate; it must itself pass gate.problem and the plain-language checks
  (locked by tests).
- `status_problem(line, view)`: does the line tagged [M<n>] state the right status - active needs the conversation date;
  risky must mention the risk; review must say "needs re-check / may be broken"; dead must say broken / killed. Recommending
  (never for review / dead), dates / amounts / claims beyond the source are checked by gate.problem for both KBs alike.
gate is imported lazily (gate imports this module at module level).

Reply text and keyword regexes are Chinese by design (owner-facing output / parsing of Chinese replies). Rejection reasons
returned by `status_problem` are fed back to Elsa's Chinese-writing model, so they stay Chinese too.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from ..timeutil import home_tz
from . import kb as K
from . import methods as M

NUMS = "①②③④⑤⑥⑦⑧⑨⑩"
MAX_LINES = 5
STEP_SHOW = 6                     # max steps listed in the drill-down line (the rest summarised as "N more")
#: "label: source text" labels in drill-down replies -> view keys (gate._own_slots strips quoted source text before the
#: recommendation check: quoting a dead method's description is faithful reporting, not a recommendation)
SLOTS = {"是什么": "content", "适用条件": "conditions", "风险": "risks", "获利": "reward"}
#: Fixed phrases in code-built replies (gate._novel doesn't treat them as unsourced claims; merged into gate.FIXED_PHRASES)
LABELS = ("是什么", "适用条件", "步骤", "风险", "获利", "来源对话", "可信度高", "可信度中", "可信度低", "别再照着做", "先别照着做",
          "照着做", "有风险", "待复核", "可能已失效", "首次", "提到", "还有", "方法库", "能用的方法", "有效的方法", "详细步骤",
          *sorted(set(M.KIND_NAMES.values())), *M.SAY.values())
RISK_RE = re.compile(r"封号|关户|关卡|砍卡|黑名单|拉黑|被封|风险|shutdown|blacklist", re.I)
REVIEW_RE = re.compile(r"待复核|可能已?失效|不确定还能不能用|很久没人提|没人提")
DEAD_RE = re.compile(r"已经?失效|失效了|被砍|砍了|不能用了|不再有效|别再照着做")
NEG_RE = re.compile(r"(?:没有?|不是|并非|无|不会|未)\s*(?:任何|什么)?\s*$")
#: "No risk" phrasing: must not appear on the line of a method with reported bans / blacklisting (the word "risk" inside
#: "no risk" must not count as a risk warning)
NO_RISK_RE = re.compile(r"(?:没有?|无|不会|未|不用担心|不怕)[^,,。;;!!??\n]{0,8}(?:风险|封号|关户|黑名单|被封|拉黑)")
#: "Someone reported it works": must not appear for a method that was only mentioned, never reported as working
WORKS_RE = re.compile(r"有效|做成|成功|能用|可用")
#: Urging the owner to follow it (must not appear for dead / review methods; same notion as gate.RECOMMEND_RE)
DO_RE = re.compile(r"照着?做|按(?:上面|这个|这些|步骤)[^,,。;;\n]{0,6}做|(?:可以|能|还能|还可以|赶紧|快|直接)\s*(?:去)?\s*(?:做|刷|搞|撸|薅|试|买|办)"
                   r"|去(?:做|刷|搞|撸|薅)|试试|上车|[做刷搞撸薅买办]就行")


def _has(rx: re.Pattern, text: str) -> bool:
    """Matched and not immediately preceded by a negation ("no risk" / "not pending review" don't count)."""
    for m in rx.finditer(text or ""):
        if NEG_RE.search(text[max(0, m.start() - 6):m.start()]):
            continue
        return True
    return False


def _day(v) -> date | None:
    return K._day(v) if v else None


#: Relative days ("昨天又有人反馈做成了" = someone reported success yesterday): checked even if an earlier line gave the date, never waved through as dated
REL_DAY_RE = re.compile(r"昨天|前天|今天|今早|刚刚|刚才|前几天|前些天|这几天|上周|上星期|这周|本周|上个?月|近日|日前"
                        r"|[一二两三四五六七八九十几半\d]+\s*(?:天|日|周|星期|个?月)(?:以?前|之前)|yesterday|today|last week|\bago\b", re.I)


def status_problem(ln: str, v: dict, dated: bool = False) -> str | None:
    """Does the [M<n>] line (or the line when only this one is discussed) state its status correctly; OK -> None.
    dated: an earlier line of this reply citing the method already gave the conversation date (a follow-up citing [M3] again
    must not have to repeat it on every line); a line that writes a date of its own is still checked."""
    from . import gate as G
    st, r = v.get("status"), v.get("ref", "")
    if st == "active":
        d = _day(v.get("status_day"))
        # an earlier line gave the date: this one may omit it; another date (today / another source's day as the report day) is still checked
        if d and not (dated and not G.dates_in(ln) and not REL_DAY_RE.search(ln)) and not any(x[1:] == (d.month, d.day) and x[0] in (None, d.year) for x in G.dates_in(ln)):
            return f"〔{r}〕那行要写对话日期「{v.get('status_note', '')}」({d.month}月{d.day}日),⛔ 只说能用不说哪天有人说的"
        if not v.get("ok_day") and _has(WORKS_RE, G._own_slots(ln, v)):
            return f"〔{r}〕还没人反馈做成过(只是有人提到):⛔ 说「有人说有效 / 做成了」"
        return None
    if st == "risky":
        if not _has(RISK_RE, ln) or NO_RISK_RE.search(ln):
            return f"〔{r}〕{v.get('status_reason', '')}:那行要明说风险(封号 / 黑名单),⛔ 当没风险的推荐"
        return None
    if st == "review":
        if not _has(REVIEW_RE, ln):
            return f"〔{r}〕{v.get('status_reason', '')}:那行要说待复核 / 可能已失效,⛔ 当有效的方法推荐"
        return None
    if st == "dead":
        if not _has(DEAD_RE, ln):
            return f"〔{r}〕{v.get('status_note', '已失效')}:那行要明说已失效,⛔ 当能用的方法推荐"
        return None
    if not re.search(r"取代", ln):
        return f"〔{r}〕已被新的方法取代:那行要明说"
    return None


def _today(res: dict) -> date:
    return K._day(res.get("today")) if res.get("today") else datetime.now(home_tz()).date()


def _line(v: dict, i: int) -> str:
    from . import gate as G
    gain = f"({G._clean(v['reward'], 24)})" if v.get("reward") else ""
    tail = ""
    if v.get("status") in M.VALID:
        tail = f"(可信度{v.get('trust') or '中'})"
    elif v.get("status") == "dead":
        tail = ",别再照着做"
    else:
        tail = ",先别照着做"
    return f"{NUMS[i]}〔{v['ref']}〕{G._clean(v['title'])}{gain}:{v.get('status_note', '')}{tail}。"


def render(res: dict) -> str:
    """Method-KB result -> reply; with `live` (not answered / "how to now", live search started) -> state searching / searched (as the offer KB, gate.live_text)."""
    from . import gate as G
    if res.get("detail"):
        return render_detail(res["detail"], _today(res))
    valid, inactive = list(res.get("methods") or []), list(res.get("methods_inactive") or [])
    where = str(res.get("where") or "") or "撸毛方法库"
    lv = G.live_text(res.get("live"))
    if not valid and not inactive:
        if res.get("routed") == "none":
            head, what = "撸毛方法库的目录里没找到你问的这类玩法", "方法我只按方法库答,库里没收录这一类,不凭印象编"
            todo = "可以说具体玩法或渠道再问(如 Canadian Tire 礼品卡、Amex retention、积分转点)"
        else:
            head, what = f"{G._clean(where, 30)}目前方法库里没有收录方法", "这个目录下暂时没有方法,新的群聊 / 论坛对话进库后才会有;不凭印象编"
            todo = "不用你做,有新的我再告诉你"
        if lv:
            return f"结论:{head},{lv[0]}。\n发生了什么:{what};{lv[1]}。\n要你做什么:{lv[2]}。"
        return f"结论:{head}。\n发生了什么:{what}。\n要你做什么:{todo}。"
    terms = res.get("terms") or []
    matched = [v for v in valid if v.get("match")]
    show = matched if terms and matched else valid
    room = min(len(inactive), 2 if show else MAX_LINES)
    show_v = show[:MAX_LINES - room]
    show_i = inactive[:MAX_LINES - len(show_v)]
    total = int(res.get("valid_n") or len(valid)) if show is valid else len(show)      # actual count (not the display cap)
    head = f"{G._clean(where, 24)}现在有 {total} 个有效的方法"
    risky = sum(v.get("status") == "risky" for v in show)
    if risky:
        head += f"(其中 {risky} 个有风险)"
    if terms and not matched and valid:
        head += f"(没有直接提到 {'、'.join(terms[:2])} 的)"
    if inactive:
        head += f",另有 {int(res.get('inactive_n') or len(inactive))} 个已失效或待复核"
    if len(show) > len(show_v):
        head += f";列出前 {len(show_v)} 个"
    lines = [f"结论:{head[:78]}。"]
    if not show_v:
        lines[0] = f"结论:{G._clean(where, 24)}现在没有有效的方法,方法库里的都已失效或待复核。"
    for i, v in enumerate(show_v + show_i):
        lines.append(("发生了什么:" if i == 0 else "") + _line(v, i))
    if show_v:
        todo = f"想看哪个的详细步骤就说编号(比如 {show_v[0]['ref']}),我给你步骤和来源对话" + (";有风险的先看清风险" if risky else "") + "。"
    else:
        todo = "不用你做,有新的我再告诉你。"
    if lv:
        todo = (todo.rstrip("。") + f";{lv[1]}。") if show_v else f"{lv[2]};{lv[1]}。"
    lines.append(f"要你做什么:{todo}")
    links = [f"〔{v['ref']}〕{G._http(v)[0]}" for v in show_v if G._http(v)]
    if links:
        lines.append("细节:来源 " + " ".join(links))
    return "\n".join(lines)


def _sources_line(v: dict) -> str:
    parts = []
    for s in (v.get("sources") or [])[:4]:
        d = _day(s.get("day"))
        say = M.SAY.get(s.get("verdict") or "", "")
        parts.append(f"{K.md(d)}{s.get('where') or '来源'}{say if s.get('verdict') != 'mention' else '提到'}")
    more = int(v.get("sources_n") or len(v.get("sources") or [])) - len(parts)
    first = _day(v.get("first_day"))
    return "、".join(parts) + (f"等 {more + len(parts)} 段" if more > 0 else "") + (f";首次 {K.md(first)}提到" if first else "")


def render_detail(v: dict, today: date | None = None) -> str:
    """Single drill-down: what / conditions / steps / risks / source conversations (with dates and feedback); dead / review ones say explicitly not to follow."""
    from . import gate as G
    ok = v.get("status") in M.VALID
    title = G._clean(v.get("title", ""), 30)
    note = v.get("status_note", "")
    if ok:
        head = f"结论:〔{v['ref']}〕{title}:{note}(可信度{v.get('trust') or '中'})。"
    else:
        head = f"结论:〔{v['ref']}〕{title}:{note},{'别再照着做' if v.get('status') == 'dead' else '先别照着做'}。"
    lines = [head, f"发生了什么:是什么:{G._clean(v.get('content') or K.NOT_FOUND, 60)};适用条件:{G._clean(v.get('conditions') or K.NOT_FOUND, 50)}"]
    steps = [x.get("text", "") for x in (v.get("steps") or {}).values() if isinstance(x, dict)]
    if steps:
        shown = "".join(f"{NUMS[i]}{G._clean(t, 40)}" for i, t in enumerate(steps[:STEP_SHOW]))
        lines.append("步骤:" + shown + (f";还有 {len(steps) - STEP_SHOW} 步" if len(steps) > STEP_SHOW else ""))
    else:
        lines.append(f"步骤:{K.NOT_FOUND}")
    lines.append(f"风险:{G._clean(v.get('risks') or K.NOT_FOUND, 60)};获利:{G._clean(v.get('reward') or K.NOT_FOUND, 30)}")
    lines.append(f"来源对话:{_sources_line(v)}")
    if v.get("status") == "dead":
        lines.append("要你做什么:这个方法已经失效了,别照着做;想看现在有效的,问我这个渠道现在有什么方法。")
    elif v.get("status") == "superseded":
        lines.append("要你做什么:这条已经被新的方法取代了,别照着做;问我这个渠道现在有什么方法看新的那条。")
    elif not ok:
        lines.append("要你做什么:很久没人提了,先别照着做;要用的话先看最新的群聊 / 论坛有没有人说还行。")
    elif v.get("status") == "risky":
        lines.append("要你做什么:先看清上面的风险再决定;照着做之前看最新的来源对话,写「未找到」的去官方页面确认。")
    else:
        lines.append("要你做什么:按上面的步骤做;照着做之前看最新的来源对话,写「未找到」的去官方页面确认。")
    if G._http(v):
        tag = {"dead": "已失效,原帖 ", "review": "待复核,原帖 ", "superseded": "已被取代,原帖 "}.get(v.get("status"), "")
        lines.append(f"细节:〔{v['ref']}〕" + tag + G._http(v)[0])
    return "\n".join(lines)
