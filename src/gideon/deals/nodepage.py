# -*- coding: utf-8 -*-
"""Deals KB: model-written per-node summary pages (design: docs/design/deals-node-page.md; store in kb.py, columns from
migration 0026).

One page per catalog node: which deals exist, gain amount / percentage, how to do it, caveats and risks, currently valid
entries with deadlines, recent updates. The same play from several sources is merged into one, with conflicting claims shown
side by side with their dates; the page is rewritten when entries change. Deals analysis uses Codex -> Claude, not local Qwen.

Division of labor (code first):
- Code: find nodes whose entries changed (`pending`, entry hash as `KB._items_hash`); build materials (`entries`: the node's
  valid entries + six steps + source dates + field change history, passed through `scrub_for_cloud`); verify model output
  (`check`); render the page (`render`: "valid entries and deadlines", "recent updates", "recently expired" are listed by
  code, never by the model); store with read-back (`KB.write_page`); reuse the last verified result if materials are unchanged.
- Model (`make_agent`, `runner.REVIEW_CHAIN` tier by tier): group entries into plays and write the name, gain, how-to,
  risks, conflicting claims (two claims + dates) and a one-line overview.
- Verification (`check`; on failure retry the same tier, then the next; all fail = nothing stored and Elsa keeps the code
  summary): refs must be the node's currently valid entries (each in exactly one play); cited refs belong to that play;
  amounts with units appear in the cited source text (or reward minus fee = net gain; percentage = reward / threshold; never
  sums); dates are the entries' start / end / seen / source / change dates, and a date next to "deadline" is the entry's end
  date; referral codes appear in source text; no links; no relative time (the page is read days later); entries not yet
  started must not be described as available now; length caps apply.
Read side (`KB.search` -> `KB.summary_view`): the stored page is served only if its hash equals the current entry hash;
otherwise code builds the summary on the fly.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import tomllib
from datetime import date, datetime
from pathlib import Path

from . import extract as X
from . import gate as G
from . import kb as K

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "deals_kb.toml"
MAX_VALID = 12                 # valid entries summarized per page (first 12 in _split order; the code list shows all)
MAX_PLAYS = 5
MAX_CONFLICTS = 2              # conflicting claims listed per play
MAX_SOURCES = 6                # sources per entry given to the model (newest)
MAX_HISTORY = 6                # field changes per entry given to the model (newest)
UPDATES_SHOW = 5               # rows in the "recent updates" section
CAPS = {"name": 30, "gain": 120, "how": 300, "risks": 200, "overview": 100, "what": 16, "say": 60}
MODEL_TEXT_MAX = 1800          # total model-written chars (the page also holds code-listed entries; category queries return 3 nodes)
TIER_TRIES = 2
ATTEMPT_TIMEOUT_S = 420
RUN_BUDGET_S = 900             # max time per round (shares ingest.lock with extraction; must not delay the next collection)
MIN_ATTEMPT_S = 90             # don't start a call with less time left than this
#: Tier unavailable (not a bad answer): not counted as a failure for this batch (else rate limits would stop retries for good)
#: unknown = runner Attempt.status when the pool's check API is unreachable (like rate_limited: this tier is unusable right now)
TRANSIENT = {"skipped", "unavailable", "rate_limited", "auth", "unknown"}
KEYS = ("plays", "overview")
NUMS = "①②③④⑤"
TEXT_FIELDS = ("merchant", "title", "content", "conditions", "reward")
# Page labels and regex word lists below match / render Chinese text (Chinese by design).
FIELD_NAMES = {"merchant": "商家", "title": "标题", "content": "内容", "conditions": "条件", "reward": "奖励", "reward_cad": "奖励金额",
               "start_day": "开始日", "end_day": "截止日", "steps": "步骤", "regions": "地区", "status": "状态"}
STATUS_WORDS = {"expired": "标为已过期", "stale": "标为可能已失效", "superseded": "被新的 offer 取代", "active": "有了截止日",
                "unverified": "没写截止日期"}
#: Relative time words: the page is read days later, so these would go stale
REL_RE = re.compile(r"今天|今日|明天|明日|后天|昨天|今晚|今早|本周|这周|下周|上周|本月|这个月|下个月|上个月|今年|明年|还剩|只剩|仅剩"
                    r"|(?:马上|即将|快要?)(?:就)?(?:截止|结束|到期|过期)|(?<![a-z])(?:today|tomorrow|tonight|this week|next week)(?![a-z])", re.I)
#: A date next to a deadline word must be the entry's end date (old end dates in conflicts come from the change history)
DEADLINE_RE = re.compile(r"截止|截至|到期|(?<![a-z])(?:deadline|ends?|expires?)(?![a-z])", re.I)
WWW_RE = re.compile(r"(?i)(?<![a-z0-9])www\.[a-z0-9-]+\.[a-z]")
#: Clause-level checks: a clause citing [O<id>] is checked against those entries only (no borrowing another entry's
#: deadline / amount). A ref cited earlier in a sentence governs later clauses (split on full-width commas, enumeration
#: commas, or ASCII comma + space) until another ref is cited; an ASCII comma followed by a digit does not split ($3,000).
SENT_RE = re.compile("[。；;！!？?\n]")
SUB_RE = re.compile("[，、]|,\\s")
#: Net gain may subtract only fees (annual / monthly / service ...); a percentage's denominator must be a threshold (spend /
#  deposit / monthly fee ...), judged by words near the amount (a spend threshold buys goods; it is not a cost).
FEE_RE = re.compile(r"(?i)年费|月费|费用|手续费|服务费|开户费|会员费|运费|押金|成本|(?<![a-z])(?:fees?|cost|charges?)(?![a-z])")
SPEND_RE = re.compile(r"(?i)消费|花费|花满|刷卡?|存入?|存款|充值|满|月费|套餐|(?<![a-z])(?:spend|spending|purchases?|deposit|buy)(?![a-z])")
#: "Net gain" words: the amount right after must be the reward or reward minus a fee
GAIN_RE = re.compile(r"(?i)净赚|净得|净收益|净拿|获利|赚了?|到手|(?<![a-z])(?:net|profit)(?![a-z])")


class PageConfigError(ValueError):
    pass


def load_config(path: Path = CONFIG) -> dict:
    """[node_page] in config/deals_kb.toml; absent = disabled (max_per_run 0)."""
    try:
        d = tomllib.loads(path.read_text(encoding="utf-8")).get("node_page")
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise PageConfigError(f"cannot read {path.name}: {e}") from e
    if d is None:
        return {"max_per_run": 0, "max_tries": 1}
    out = {}
    for k, lo, hi in (("max_per_run", 0, 10), ("max_tries", 1, 5)):
        v = d.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise PageConfigError(f"[node_page] {k} must be an integer {lo}–{hi}")
        out[k] = v
    return out


# ---------------------------------------------------------------- materials

def _day_of(v) -> str:
    d = K.local_day(v)
    return d.isoformat() if d else ""


def _src_day(s: dict) -> str:
    return _day_of(s.get("posted_at")) or _day_of(s.get("fetched_at"))


def entries(valid: list[dict], srcs: list[dict], hist: list[dict], today: date) -> list[dict]:
    """Valid entries -> materials for the model and the checker (the same scrubbed copy, so checks match what the model saw).
    history = field changes (before / after of merchant / title / content / conditions / reward / start / end, plus the date
    of the source that caused it); older conflicting claims live here."""
    from ..agents.high import scrub_for_cloud as sc
    out = []
    for o in valid[:MAX_VALID]:
        oid = int(o["id"])
        mine = [s for s in srcs if int(s["offer_id"]) == oid]
        by_url = {s["url"]: _src_day(s) for s in mine}
        steps = o.get("steps") or {}
        changes = []
        for h in hist:
            if int(h["offer_id"]) != oid or h.get("event") != "updated":
                continue
            before, after = h.get("before") or {}, h.get("after") or {}
            ch = {f: [sc(str(before.get(f) if before.get(f) is not None else "")), sc(str(after.get(f) if after.get(f) is not None else ""))]
                  for f in K.MERGE_FIELDS if f in after}
            if not ch:
                continue
            url = str(h.get("reason") or "").removeprefix("来源 ").strip()   # "来源 <url>" history data marker
            changes.append({"day": by_url.get(url) or _day_of(h.get("at")), "changed": ch})
        out.append({
            "ref": K.ref(o), "status": o["status"], "status_note": K.status_note(o, today), "not_started": K.not_started(o, today),
            **{f: sc(str(o.get(f) or "")) for f in TEXT_FIELDS},
            "steps": {k: sc(str(steps.get(k) or K.NOT_FOUND)) for k in K.STEP_KEYS},
            "reward_cad": float(o["reward_cad"]) if o.get("reward_cad") is not None else None,
            "regions": list(o.get("regions") or []), "start_day": str(o.get("start_day") or ""), "end_day": str(o.get("end_day") or ""),
            "seen_day": _day_of(o.get("last_seen")), "first_day": _day_of(o.get("first_seen")),
            "ymmv": "ymmv" in (o.get("flags") or []), "credibility": o.get("credibility"),
            "sources": [{"kind": s.get("kind") or "", "day": _src_day(s), "says_ended": bool(s.get("says_ended"))} for s in mine][-MAX_SOURCES:],
            "history": changes[-MAX_HISTORY:],
        })
    return out


def input_hash(ents: list[dict]) -> str:
    """Fingerprint of model input: entry hash changed but materials didn't (a refetch only bumped versions) -> reuse the last
    verified result instead of calling the model again."""
    return hashlib.sha256(json.dumps(ents, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


# LLM prompt (Chinese by design: output is the Chinese node page).
PROMPT = """你在给 Alex 的撸毛知识库写一个目录节点的综述页。节点:{title}({node})。今天 {today}(本地)。
下面是库里这个节点现在**有效**的条目(代码已按今天判过状态;status=unverified = 原文没写截止日期;not_started=true = 还没到开始日)。
条目原文 / 步骤是前面从论坛、官网整理入库的;sources 是佐证来源(类别 + 日期),history 是字段被新来源改过的前后值(day = 带来改动的来源日期)。
<<<条目
{entries}
条目>>>

要做的:把条目按「玩法」归并 —— 同一个玩法(同一商家的同一类活动,不同来源 / 不同期)合成一个 play,refs 列它用到的全部条目编号;
不同玩法分开(最多 {max_plays} 个;零散的可以合成一个「其他」)。每个 play 写:
- name:玩法名(≤{c_name} 字),如「携号转网送月供减免」
- gain:获利(≤{c_gain} 字):能拿到多少;净赚就写「奖励 − 年费」这种两个原文金额相减;获利百分比 = 一个原文金额 ÷ 另一个原文金额
  (同币种,如奖励 ÷ 消费门槛),写「约 X%」并说是哪两个数相除;积分 / 里程原文没写值多少钱的 ⛔ 换算成钱
- how:怎么操作(≤{c_how} 字):按 steps 原文整理成 1、2、3 步;原文是「未找到」的步骤就说原文没写,⛔ 自己补
- risks:注意事项与风险(≤{c_risks} 字):caveats / conditions 里的坑、ymmv(有人说不一定成)、只有一个来源 / 可信度低
- conflicts:同一玩法不同来源 / 前后说法不一样(金额、截止日、条件)时列出来(最多 {max_conf} 处),每处
  {{"what": "哪一项(≤{c_what} 字)", "says": [{{"ref": "O3", "day": "YYYY-MM-DD", "text": "那个说法(≤{c_say} 字)"}}, … 2–3 个]}};
  day 是那个说法的来源日期(该条目 sources[].day / history[].day / seen_day);旧说法在 history 的前值里。没有冲突写 []
最后 overview:一句话(≤{c_over} 字)说这个节点现在最值得撸的是哪个,引编号写〔O3〕。

硬规则(代码逐条核,不合格打回重写):
① refs 只能用上面条目的编号;每个条目都要归进某个 play,一个条目只进一个 play。
② 文字里要引编号写〔O3〕,只能引这个 play 的 refs(overview 可以引任何上面的编号)。
③ 金额 / 积分 / 百分比只按上面 gain 的规则来,数字连单位照原文($ / 加元 / 美元 / 积分 / %),⛔ 编数、⛔ 把美元写成加元。
④ 日期只能是这些条目的开始 / 截止 / 看到 / 来源 / 改动日期;「截止」紧挨的日期必须是条目的截止日;截止日可以不写(代码另列「当前有效条目与截止日」)。
⑤ ⛔ 写链接 / 网址;⛔ 写相对时间(今天 / 明天 / 下周 / 本月 / 今年 / 还剩 N 天 / 即将截止):这页会存起来过几天才读,只写具体日期。
⑥ not_started=true 的条目 ⛔ 说现在就能办 / 已开始。推荐码只能是原文里有的。
⑦ 字段都写一行字(不换行);全部文字合计 ≤ {text_max} 字。
只交一个 JSON:{{"plays": [{{"name": "", "refs": [""], "gain": "", "how": "", "risks": "", "conflicts": []}}], "overview": ""}}
"""


def prompt(title: str, node: str, ents: list[dict], today: date) -> str:
    return PROMPT.format(title=title, node=node, today=today.isoformat(),
                         entries=X._fenced(json.dumps(ents, ensure_ascii=False, indent=1)), max_plays=MAX_PLAYS,
                         max_conf=MAX_CONFLICTS, text_max=MODEL_TEXT_MAX, **{f"c_{k}": v for k, v in CAPS.items() if k != "overview"},
                         c_over=CAPS["overview"])


# ---------------------------------------------------------------- code verification
# Rejection reasons are fed back into the Chinese prompt for a retry, so they stay Chinese by design.

def _blob(ents: list[dict], history: bool) -> str:
    """Source text of these entries (fields separated by a full stop so a trailing currency never sticks to the next number, as
    gate._own_blob); history = include before / after change values."""
    parts = []
    for e in ents:
        parts += [e[f] for f in TEXT_FIELDS] + list(e["steps"].values())
        if history:
            parts += [v for h in e["history"] for pair in h["changed"].values() for v in pair]
    return "\n。\n".join(p for p in parts if p)


def _days(ents: list[dict], history: bool) -> list[tuple]:
    """Dates these entries know [(y, m, d)]: start / end / seen / first-seen / source dates (+ change dates with history) +
    dates written in the source text."""
    out = []
    for e in ents:
        for v in [e["start_day"], e["end_day"], e["seen_day"], e["first_day"]] + [s["day"] for s in e["sources"]] \
                + ([h["day"] for h in e["history"]] if history else []):
            d = K._day(v)
            if d:
                out.append((d.year, d.month, d.day))
    return out + X.dates_cited(_blob(ents, history))


def _end_days(ents: list[dict], history: bool) -> list[tuple]:
    out = []
    for e in ents:
        vals = [e["end_day"]] + ([p[i] for h in e["history"] for f, p in h["changed"].items() if f == "end_day" for i in (0, 1)]
                                 if history else [])
        for v in vals:
            d = K._day(v)
            if d:
                out.append((d.year, d.month, d.day))
    return out


def _same_day(d: tuple, have: list[tuple]) -> bool:
    y, mo, dd = d
    return any(mo == m2 and dd == d2 and (y is None or y2 is None or y == y2) for y2, m2, d2 in have)


def _evidence_days(e: dict) -> list[tuple]:
    """A conflict claim's day must be when someone said it: source / change / seen / first-seen date (not start / end or text dates)."""
    out = []
    for v in [e["seen_day"], e["first_day"]] + [s["day"] for s in e["sources"]] + [h["day"] for h in e["history"]]:
        d = K._day(v) if v else None
        if d:
            out.append((d.year, d.month, d.day))
    return out


#: Context boundary around amounts (incl. ASCII comma; thousands separators are inside the amount match and unaffected)
CTX_SEP_RE = re.compile("[。；;！!？?\n，,、]")


def _ctx_money(blob: str, rx: re.Pattern) -> list[tuple]:
    """Amounts in blob adjacent to rx words: 12 chars before (up to the previous amount / separator) and after (up to the next)."""
    t = G.URL_RE.sub(" ", blob or "")
    ms = list(G.MONEY_RE.finditer(t))
    out = []
    for i, m in enumerate(ms):
        before = CTX_SEP_RE.split(t[max(ms[i - 1].end() if i else 0, m.start() - 12):m.start()])[-1]
        after = CTX_SEP_RE.split(t[m.end():min(ms[i + 1].start() if i + 1 < len(ms) else len(t), m.end() + 12)])[0]
        if rx.search(before) or rx.search(after):
            out += G.money(m.group(0))
    return out


def money_problem(text: str, blob: str, *, rewards: str = "", derive: bool = True) -> str | None:
    """Every amount (with unit) in text must be in blob, or equal a reward amount (rewards: reward / title) minus a **fee** in
    blob (same unit; net gain = reward - annual fee; never arbitrary differences like threshold - fee, never sums). Percentages
    must be in blob or equal a reward amount / a **threshold** amount (spend / deposit / monthly fee, same currency, ±0.5 pp).
    Points like "100k pts" must be in blob (as extract.money_problem). derive=False (quoted conflict claims): only amounts
    present verbatim, no derivation."""
    have, rw = G.money(blob), G.money(rewards)
    fees, spends = _ctx_money(blob, FEE_RE), _ctx_money(blob, SPEND_RE)
    t, cur = G.URL_RE.sub(" ", text or ""), 0
    for raw, x, units in G.money(text):
        at = t.find(raw, cur)
        cur = at + len(raw) if at >= 0 else cur
        if at >= 0 and GAIN_RE.search(t[max(0, at - 8):at]) and "pct" not in units:
            # After a "net gain" word the number must be the reward itself or reward - fee (not a spend threshold).
            if any(abs(x - y) < 0.005 and units & u for _r, y, u in rw):
                continue
        elif any(abs(x - y) < 0.005 and units & u for _r, y, u in have):
            continue
        if not derive:
            return f"金额「{raw}」在这条条目那天的原文里没有(说法要照来源原样写)"
        if "pct" in units:
            ok = any(b > 0 and (ua & ub) and "pct" not in ua and "pct" not in ub and abs(a - b) >= 0.005
                     and abs(100 * a / b - x) <= 0.5 for _r1, a, ua in rw for _r2, b, ub in spends)
        else:
            ok = any((ua & ub & units) and a - b > 0.005 and abs(a - b - x) < 0.005 for _r1, a, ua in rw for _r2, b, ub in fees)
        if not ok:
            return f"金额「{raw}」在引的条目原文里没有,也不是奖励 − 费用(净赚)/ 奖励 ÷ 消费或存款门槛(百分比)"
    pts = X._points(blob) + [y for _r, y, u in have if u & {"pts", "miles"}]
    for x in X._points(text):
        if not any(abs(x - y) < 0.005 for y in pts):
            return f"积分「{x:g}」在引的条目原文里没有"
    return None



def _cited(text: str) -> list[str]:
    return list(dict.fromkeys([f"O{x}" for x in G.CITE_RE.findall(text)] + [f"O{x}" for x in G.OFFER_REF_RE.findall(text)]))


def _rewards(ents: list[dict], history: bool) -> str:
    parts = [e[f] for e in ents for f in ("reward", "title")]
    if history:
        parts += [v for e in ents for h in e["history"] for f, pair in h["changed"].items() if f in ("reward", "title") for v in pair]
    return "\n。\n".join(p for p in parts if p)


def _clause_problem(t: str, ents: list[dict], *, history: bool, derive: bool) -> str | None:
    blob = _blob(ents, history)
    why = money_problem(t, blob, rewards=_rewards(ents, history), derive=derive)
    if why:
        return why
    have = _days(ents, history)
    for d in X.dates_cited(t):
        if not _same_day(d, have):
            return f"日期 {f'{d[0]}-' if d[0] else ''}{d[1]}-{d[2]} 不是{'、'.join(e['ref'] for e in ents)}的开始 / 截止 / 看到 / 来源 / 改动日期"
    ends = _end_days(ents, history)
    for m in DEADLINE_RE.finditer(t):
        near = X.dates_cited(t[m.end():m.end() + 16])[:1]
        before = [d for d in X.dates_cited(t[max(0, m.start() - 14):m.start()]) if d]
        near += before[-1:] if re.search(r"(?:[日号]|\d)\s*(?:前|之前|为止)?\s*$", t[:m.start()]) else []
        for d in near:
            if not _same_day(d, ends):
                return f"「{m.group(0)}」紧挨的日期 {d[1]}月{d[2]}日 不是{'、'.join(e['ref'] for e in ents)}的截止日"
    for c in X.CODE_RE.findall(t):
        if c not in blob:
            return f"码「{c}」在引的条目原文里没有"
    return None


def text_problem(text: str, ents: list[dict], *, refs: set[str], history: bool = False, derive: bool = True) -> str | None:
    """Does model-written text match the entries it may cite (refs = citable ids; history = also accept change values;
    derive = allow derived net gain / percentage)? Checked per clause: a clause citing ids uses only those entries."""
    if X.URL_IN_TEXT_RE.search(text) or WWW_RE.search(text):
        return "⛔ 写链接 / 网址(链接在条目里,Elsa 会从条目给)"
    m = REL_RE.search(text)
    if m:
        return f"⛔ 写相对时间「{m.group(0)}」(这页会存起来过几天才读),只写具体日期"
    for r in _cited(text):
        if r not in refs:
            return f"引了〔{r}〕,它不是这里能引的条目(只能引 {'、'.join(sorted(refs)) or '无'})"
    by_ref = {e["ref"]: e for e in ents}
    t = G.URL_RE.sub(" ", text)
    for sent in SENT_RE.split(t):
        cur: list[dict] = []
        for clause in SUB_RE.split(sent):
            if not clause.strip():
                continue
            cur = [by_ref[r] for r in _cited(clause) if r in by_ref] or cur
            why = _clause_problem(clause, cur or ents, history=history, derive=derive)
            if why:
                return why
    if any(e["not_started"] for e in ents):
        said = G._claims_now(text)
        if said:
            return f"引的条目里有还没到开始日的,⛔ 说现在就能办 / 已开始(「{said}」)"
    return None


def _as_of(e: dict, d: date) -> dict:
    """The entry as of day d: fields changed after d take their pre-change value (so swapped old / new claims are caught)."""
    at: dict[str, str] = {}
    for h in sorted(e["history"], key=lambda h: h["day"] or ""):
        if (h["day"] or "") > d.isoformat():
            for f, pair in h["changed"].items():
                at.setdefault(f, pair[0])
    return {**e, **{f: v for f, v in at.items() if f in TEXT_FIELDS or f in ("start_day", "end_day")}, "history": []}


def _iso(v) -> date | None:
    """Model-written YYYY-MM-DD -> date; invalid -> None (so K._day's KBError can't crash the check)."""
    if not isinstance(v, str) or not K.DAY_RE.match(v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def _str(v, name: str, cap: int, *, required: bool = True) -> tuple[str, str | None]:
    if not isinstance(v, str):
        return "", f"{name} 要是字符串"
    s = " ".join(v.split())
    if required and not s:
        return "", f"{name} 不能空"
    if len(s) > cap:
        return "", f"{name} 太长(≤ {cap} 字)"
    return s, None


def check(data, ents: list[dict], today: date | None = None) -> str | None:
    """Is the model output acceptable -> rejection reason (sent back for a fix) / None. today is unused (not_started is
    already computed in the materials)."""
    if not isinstance(data, dict):
        return "要一个 JSON 对象"
    plays = data.get("plays")
    if not isinstance(plays, list) or not 1 <= len(plays) <= MAX_PLAYS:
        return f"plays 要是 1–{MAX_PLAYS} 个玩法的列表"
    by_ref = {e["ref"]: e for e in ents}
    seen: dict[str, int] = {}
    total = 0
    for i, p in enumerate(plays, 1):
        if not isinstance(p, dict):
            return f"第 {i} 个 play 要是对象"
        refs = p.get("refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs):
            return f"第 {i} 个 play 的 refs 要是非空的编号列表"
        refs = [r.strip().upper() for r in refs]
        for r in refs:
            if r not in by_ref:
                return f"第 {i} 个 play 的 {r} 不是这个节点现在有效的条目(只能用给你的编号)"
            if seen.get(r) == i:
                return f"第 {i} 个 play 的 refs 里 {r} 写了两遍"
            if r in seen:
                return f"{r} 归进了两个 play(第 {seen[r]} 和第 {i} 个),一个条目只进一个"
            seen[r] = i
        mine = [by_ref[r] for r in refs]
        for f in ("name", "gain", "how", "risks"):
            s, why = _str(p.get(f), f"第 {i} 个 play 的 {f}", CAPS[f])
            if why:
                return why
            total += len(s)
            why = text_problem(s, mine, refs=set(refs))
            if why:
                return f"第 {i} 个 play 的 {f}:{why}"
        conf = p.get("conflicts", [])
        if not isinstance(conf, list) or len(conf) > MAX_CONFLICTS:
            return f"第 {i} 个 play 的 conflicts 要是 ≤ {MAX_CONFLICTS} 处的列表"
        for c in conf:
            if not isinstance(c, dict):
                return f"第 {i} 个 play 的 conflicts 每处要是对象"
            what, why = _str(c.get("what"), f"第 {i} 个 play 冲突的 what", CAPS["what"])
            if why:
                return why
            why = text_problem(what, mine, refs=set(refs), history=True, derive=False)
            if why:
                return f"第 {i} 个 play 冲突的 what:{why}"
            total += len(what)
            says = c.get("says")
            if not isinstance(says, list) or not 2 <= len(says) <= 3:
                return f"第 {i} 个 play 冲突「{what}」的 says 要 2–3 个说法"
            for s in says:
                if not isinstance(s, dict) or not isinstance(s.get("ref"), str):
                    return f"第 {i} 个 play 冲突「{what}」每个说法要有 ref / day / text"
                r = s["ref"].strip().upper()
                if r not in refs:
                    return f"第 {i} 个 play 冲突「{what}」引的 {r} 不是这个 play 的条目"
                e = by_ref[r]
                d = _iso(s.get("day"))
                if d is None:
                    return f"第 {i} 个 play 冲突「{what}」{r} 的 day 要写真日期 YYYY-MM-DD"
                if not _same_day((d.year, d.month, d.day), _evidence_days(e)):
                    return f"第 {i} 个 play 冲突「{what}」{r} 的 day {d.isoformat()} 不是这条的来源 / 改动 / 看到日期"
                txt, why = _str(s.get("text"), f"第 {i} 个 play 冲突「{what}」{r} 的 text", CAPS["say"])
                if why:
                    return why
                total += len(txt)
                why = text_problem(txt, [_as_of(e, d)], refs={r}, derive=False)
                if why:
                    return f"第 {i} 个 play 冲突「{what}」{r} 的说法:{why}"
    miss = [r for r in by_ref if r not in seen]
    if miss:
        return f"{'、'.join(miss[:4])} 没归进任何 play(每个条目都要归进一个玩法)"
    ov, why = _str(data.get("overview", ""), "overview", CAPS["overview"], required=False)
    if why:
        return why
    total += len(ov)
    why = text_problem(ov, ents, refs=set(by_ref))
    if why:
        return f"overview:{why}"
    if total > MODEL_TEXT_MAX:
        return f"全部文字 {total} 字,超过 {MODEL_TEXT_MAX} 字"
    return None


# ---------------------------------------------------------------- page rendering (user-facing Chinese)

def _one(v) -> str:
    return " ".join(str(v or "").split())


def _updates(valid: list[dict], inactive: list[dict], hist: list[dict]) -> list[str]:
    """"Recent updates": latest changes to these entries (new / fields changed by a new source / status change), newest first."""
    refs = {int(o["id"]): K.ref(o) for o in valid + inactive}
    rows = sorted((h for h in hist if int(h["offer_id"]) in refs), key=lambda h: (str(h.get("at") or ""), int(h["id"])), reverse=True)
    out = []
    for h in rows[:UPDATES_SHOW]:
        after = h.get("after") or {}
        if h.get("event") == "created":
            what = "新收录"
        elif h.get("event") == "status":
            what = STATUS_WORDS.get(str(after.get("status")), "状态变了")
        else:
            what = "更新了" + "、".join(FIELD_NAMES.get(f, f) for f in after) if after else "有新来源佐证"
        out.append(f"{K.md(K.local_day(h.get('at')))}〔{refs[int(h['offer_id'])]}〕{what}")
    return out


def render(title: str, data: dict, valid: list[dict], inactive: list[dict], hist: list[dict], today: date) -> str:
    """Full page: model-written plays / gain / how-to / risks / conflicts + code-listed valid entries with deadlines, recent
    updates and recently expired."""
    up = sum(K.not_started(o, today) for o in valid)
    a = sum(o["status"] == "active" for o in valid)
    lines = [f"{title}综述({K.md(today)}整理):有效 {a} 条,没写截止日期 {len(valid) - a} 条" + (f"(其中 {up} 条还没开始)" if up else "")]
    if _one(data.get("overview")):
        lines.append(f"一句话:{_one(data['overview'])}")
    lines.append("【有哪些毛可撸】")
    for i, p in enumerate(data["plays"]):
        lines.append(f"{NUMS[i]} {_one(p['name'])}" + "".join(f"〔{r.strip().upper()}〕" for r in p["refs"]))
        lines.append(f"  获利:{_one(p['gain'])}")
        lines.append(f"  怎么操作:{_one(p['how'])}")
        lines.append(f"  注意与风险:{_one(p['risks'])}")
        for c in p.get("conflicts") or []:
            says = ";".join(f"〔{s['ref'].strip().upper()}〕{K.md(s['day'])}说「{_one(s['text'])}」" for s in c["says"])
            lines.append(f"  说法不一({_one(c['what'])}):{says}")
    lines.append("【当前有效条目与截止日】")
    for o in valid[:MAX_VALID]:
        lines.append(f"〔{K.ref(o)}〕{_one(o['title'])}" + (f":{_one(o['reward'])}" if o.get("reward") else "") + f";{K.status_note(o, today)}")
    if len(valid) > MAX_VALID:
        lines.append(f"……还有 {len(valid) - MAX_VALID} 条有效")
    ups = _updates(valid, inactive, hist)
    if ups:
        lines.append("【最近更新】" + ";".join(ups))
    if inactive:
        lines.append("【最近失效】" + ";".join(f"〔{K.ref(o)}〕{_one(o['title'])}({K.status_note(o, today)})" for o in inactive[:3]))
    return "\n".join(lines)


# ---------------------------------------------------------------- model (via runner)

def make_agent(*, run_agent_fn=None, log=print, timeout_s: int = ATTEMPT_TIMEOUT_S, clock=time.monotonic):
    """-> agent(prompt, check, deadline=None) -> (verified data | None, tier, note, judged).
    judged = some tier actually returned something that was judged (rejected / timed out / errored); tiers merely unavailable
    (TRANSIENT) or out of time = False, and the caller does not count it as a failure. No call is started without
    MIN_ATTEMPT_S left before deadline (clock time), and each timeout is capped at the deadline.
    Chain-order exception (design decision): deals analysis skips local Qwen and goes Codex (codex.default) -> Claude.
    Each `runner.REVIEW_CHAIN` tier is called separately via `run_agent_fn(task, chain=(tier,))`, tier=default, tools=none.
    Output must pass check; on failure the reason is appended and the same tier retries (up to TIER_TRIES), then the next
    tier; a tier with no result moves on immediately. The Claude tier is skipped when the prompt exceeds
    `extract.PROMPT_MAX_BYTES` (E2BIG). Prompts pass `scrub_for_cloud` before leaving the host."""
    def agent(text: str, check_fn, deadline: float | None = None):
        from ..agents.high import scrub_for_cloud
        from ..agents.runner import REVIEW_CHAIN, AgentTask, active_chain
        fn = run_agent_fn
        if fn is None:
            from ..agents.runner import run_agent as fn
        text, notes, judged = scrub_for_cloud(text), [], False
        for name in active_chain(REVIEW_CHAIN):     # current order codex → agy → claude (claude ahead of agy until month end)
            for k in range(TIER_TRIES):
                left = timeout_s if deadline is None else deadline - clock()
                if left < MIN_ATTEMPT_S:
                    notes.append("out of time this round, not called again")
                    log(f"model summary failed: {'; '.join(notes)}")
                    return None, "", "; ".join(notes), judged
                if name == "claude" and len(text.encode()) > X.PROMPT_MAX_BYTES:
                    notes.append(f"{name}: prompt is {len(text.encode())} bytes, over the single-argument limit; not called")
                    judged = True
                    break
                task = AgentTask(name="deals-node-page", prompt=text, expect="json", required_keys=("plays",), tools="none",
                                 timeout_sec=int(min(timeout_s, left)), priority="background", tier="default", max_claude_attempts=2)
                res = fn(task, chain=(name,))
                st = res.attempts[-1].status if res.attempts else ""
                if res.ok:
                    judged = True
                    why = check_fn(res.data)
                    if not why:
                        return (res.data, name, f"summarized by {name}" + (f" (attempt {k + 1})" if k else "")
                                + (f"; earlier: {'; '.join(notes)}" if notes else ""), True)
                elif st == "invalid_output":
                    judged = True
                    # retry reason for the model (Chinese by design)
                    why = f"要一个 JSON 对象,键:{'、'.join(KEYS)}"
                else:
                    judged = judged or st not in TRANSIENT
                    notes.append(f"{name}: {res.summary()}"[:200])
                    break
                notes.append(f"{name}: rejected ({why})"[:200])
                text = X._retry_note(text, scrub_for_cloud(why))
        log(f"model summary failed: {'; '.join(notes)}")
        return None, "", "; ".join(notes) or "no usable model tier", judged
    return agent


# ---------------------------------------------------------------- one round

def pending(kb: K.KB, *, now: datetime, max_tries: int, only: list[str] | None = None, force: bool = False) -> list[dict]:
    """Nodes needing a new summary: has valid entries, stored page hash differs, and this batch hasn't hit the failure limit
    (force = rewrite all of `only`). Most recently active nodes first."""
    valid, inactive = kb._split(kb.offers(), now)
    rows = kb.node_rows()
    out = []
    for n in kb.cat.nodes:
        if only is not None and n.id not in only:
            continue
        v = [o for o in valid if o["node"] == n.id]
        if not v:
            continue
        iv = [o for o in inactive if o["node"] == n.id]
        h = kb._items_hash(v, iv)
        r = rows.get(n.id) or {}
        if not force:
            if r.get("page_hash") == h:
                continue
            if r.get("page_try_hash") == h and int(r.get("page_tries") or 0) >= max_tries:
                continue
        out.append({"node": n.id, "title": n.title, "valid": v, "inactive": iv, "hash": h, "row": r,
                    "recent": max(str(o.get("last_seen") or "") for o in v)})
    out.sort(key=lambda x: x["recent"], reverse=True)
    return out


def run(kb: K.KB, agent, *, now: datetime, max_n: int, max_tries: int, only: list[str] | None = None, force: bool = False,
        dry: bool = False, log=print, budget_s: float = RUN_BUDGET_S, clock=time.monotonic) -> dict:
    """Write model summaries for pending nodes (at most max_n, at most budget_s seconds). An error affects only its node
    (logged, retried next round). -> {"ready", "pending", "written", "reused", "failed", "skipped", "errors", "pages" (dry only)}."""
    from ..dev import backlogdb as BD
    out = {"ready": True, "pending": 0, "written": [], "reused": [], "failed": [], "skipped": [], "errors": 0, "pages": {}}
    if max_n <= 0:
        return out
    if not kb.page_ready():
        out["ready"] = False
        log("node summaries: migration 0026 not applied on the NAS DB (deals_node has no page columns); skipping — run backlog db migrate --execute")
        return out
    today = K._today(now)
    deadline = clock() + budget_s
    todo = pending(kb, now=now, max_tries=max_tries, only=only, force=force)
    out["pending"] = len(todo)
    for p in todo[:max_n]:
        node, v, iv, h, row = p["node"], p["valid"], p["inactive"], p["hash"], p["row"]
        if deadline - clock() < MIN_ATTEMPT_S:
            out["skipped"].append({"node": node, "why": "out of time this round"})
            log(f"node {node}: out of time this round, summary deferred")
            continue
        try:
            ids = [int(o["id"]) for o in v + iv[:K.INACTIVE_SHOW]]
            srcs, hist = kb.sources(ids), kb.histories(ids)
            ents = entries(v, srcs, hist, today)
            ih = input_hash(ents)
            reused = bool(row.get("page_input") == ih and row.get("page_raw") and not check(row["page_raw"], ents, today))
            if reused and not force:
                data, by, note, judged = row["page_raw"], row.get("page_by") or "", "materials unchanged, reusing last verified result", True
            else:
                reused = False
                data, by, note, judged = agent(prompt(p["title"], node, ents, today), lambda d: check(d, ents, today), deadline=deadline)
            if data is None:
                # All tiers unavailable / out of time (judged=False): not counted; only real rejections / timeouts / errors count.
                counted = judged and not dry
                tries = kb.page_failed(node, h, note) if counted else 0
                out["failed"].append({"node": node, "why": note[:300], "tries": tries, "counted": counted})
                log(f"node {node}: summary not written ({f'try {tries} for this batch' if counted else 'not counted'}): {note[:300]}")
                continue
            page = render(p["title"], data, v, iv, hist, today)
            if dry:
                out["pages"][node] = page
                (out["reused"] if reused else out["written"]).append({"node": node, "by": by})
                continue
            if kb._items_hash(*kb.node_view(node, now=now)) != h:
                # Entries changed during generation: the page is stale, don't store it; rewrite next round.
                out["skipped"].append({"node": node, "why": "entries changed during generation"})
                log(f"node {node}: entries changed during generation; not stored, rewrite next round")
                continue
            kb.write_page(node, page, h, by=by, raw=data, input_hash=ih, now=now)
            (out["reused"] if reused else out["written"]).append({"node": node, "by": by})
            log(f"node {node}: summary stored ({by}; {note[:120]})")
        except (BD.DbError, K.UnknownWrite, ValueError) as e:
            # ValueError covers KBError, read-back JSONDecodeError (old rows with U+2028) and encoding errors: only this node fails.
            out["errors"] += 1
            log(f"node {node}: summary incomplete this round: {type(e).__name__}: {str(e)[:200]}")
    return out
