# -*- coding: utf-8 -*-
"""Type, location and judgement of calling / texting numbers (design: docs/design/phone-guard.md).

Everything decidable from the number's form is in code; location uses the offline library phonenumbers (not installed = "查不到" unknown, ⛔ no network, no guessing).
Only ordinary mobile / landline / foreign numbers that can't be judged are put to the model (runner default chain, local tier first), **given only the number and the items found above**.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

UNKNOWN_WHERE = "查不到"
VERDICTS = ("像正常个人号码", "像营销或诈骗", "像机构号码", "查不到")
#: mainland mobile prefixes (digits 2-3): in 16x only 162/165/166/167, so North American area codes don't collide
_CN_MOBILE = re.compile(r"1(3\d|4[5-9]|5[0-35-9]|6[2567]|7[0-8]|8\d|9[0-35-9])\d{8}")
_VIRTUAL = ("162", "165", "167", "170", "171")
_CARRIERS = (("10086", "中国移动"), ("10085", "中国移动"), ("10010", "中国联通"), ("10000", "中国电信"))


@dataclass(frozen=True)
class Number:
    raw: str                 # as read on the phone
    label: str               # number type
    e164: str = ""           # for location lookup; empty = none
    verdict: str = ""        # conclusion code can reach; empty = ask the model


def classify(address: str) -> Number:
    """Number-form rules (pure function)."""
    raw = str(address or "").strip()
    s = re.sub(r"[\s\-()]", "", raw)
    if raw in ("", "-1", "-2", "-3", "NULL"):        # the system records "unknown / hidden" as negatives, ⛔ stripping the minus first
        return Number(raw, "号码未显示", verdict="对方隐藏了号码,判不了")
    if not re.fullmatch(r"\+?\d+", s):
        return Number(raw, "字母发送方", verdict="平台用名字发的短信,不是普通号码")
    if s.startswith("00") and len(s) > 6:
        s = "+" + s[2:]
    if s.startswith("+") and not s.startswith("+86"):
        return Number(raw, "境外号码", e164=s)
    plus = s.startswith("+86")
    n = s[3:] if plus else (s[2:] if len(s) == 13 and s.startswith("861") else s)
    for prefix, who in _CARRIERS:
        if n.startswith(prefix):
            return Number(raw, f"{who}官方号", verdict="运营商官方号码")
    if n.startswith("106") and len(n) >= 7:
        return Number(raw, "106 短信通道号", verdict="企业 / 平台群发短信用的号段")
    if n.startswith("12") and len(n) in (5, 6):
        return Number(raw, "12 开头热线", verdict="政府 / 公共服务热线号段")
    if n.startswith(("95", "96")) and 5 <= len(n) <= 8:
        return Number(raw, f"{n[:2]} 开头客服号", verdict="银行 / 保险 / 大企业客服号段")
    if n.startswith(("400", "800")) and len(n) == 10:
        return Number(raw, f"{n[:3]} 客服电话", verdict="企业客服电话号段")
    if _CN_MOBILE.fullmatch(n):
        if not plus and len(n) == 11 and n[1:4] in ("778",):      # +1 778 local area code looks like the mainland 177 prefix
            return Number(raw, "大陆手机号,也可能是本地 +1 778 号码", e164="+" + n)
        if n.startswith(_VIRTUAL):
            return Number(raw, "虚拟运营商手机号", e164="+86" + n, verdict="虚拟号段,营销 / 诈骗电话常用,当心")
        return Number(raw, "大陆手机号", e164="+86" + n)
    if n.startswith("0") and 10 <= len(n) <= 12:
        return Number(raw, "大陆座机", e164="+86" + n[1:])
    if plus:
        return Number(raw, "大陆号码", e164="+86" + n)
    if re.fullmatch(r"1[2-9]\d{9}", n):
        return Number(raw, "北美号码(+1)", e164="+" + n)
    if re.fullmatch(r"[2-9]\d{9}", n):
        return Number(raw, "像北美号码(没带 +1)", e164="+1" + n)
    if len(n) <= 8:
        return Number(raw, "短号", verdict="短号,按形态认不出是谁")
    return Number(raw, "认不出的号段", e164="+" + n)


def where(num: Number) -> str:
    """Offline location + carrier (in Chinese)."""
    if not num.e164:
        return UNKNOWN_WHERE
    try:
        import phonenumbers
        from phonenumbers import carrier, geocoder
    except ImportError:
        return "查不到(离线归属地库还没装)"
    try:
        p = phonenumbers.parse(num.e164, None)
        if not phonenumbers.is_possible_number(p):
            return UNKNOWN_WHERE
        got = [geocoder.description_for_number(p, "zh"), carrier.name_for_number(p, "zh")]
    except phonenumbers.NumberParseException:
        return UNKNOWN_WHERE
    return " ".join(x for x in got if x) or UNKNOWN_WHERE


PROMPT = """一个中国大陆手机卡刚接到陌生来电(已自动拒接)。只根据下面几项判断这个号码像什么。
你没有联网,也没有号码黑名单,不认识任何具体号码;单看号码判不出来就老实答「查不到」。
号码:{raw}
类型:{label}
归属地:{where}
只输出 JSON:{{"verdict": "<像正常个人号码 | 像营销或诈骗 | 像机构号码 | 查不到>", "reason": "<一句中文理由,不超过 40 字>"}}"""


def judge(num: Number, location: str, run_agent_fn=None) -> str:
    """→ a one-line judgement for Alex. Code-decidable ones directly; model ones: invalid result / all failed = "查不到" (unknown)."""
    if num.verdict:
        return num.verdict
    if run_agent_fn is None:
        from ..agents.runner import run_agent as run_agent_fn
    from ..agents.base import AgentTask
    task = AgentTask(name="phone-number-judge", prompt=PROMPT.format(raw=num.raw[:30], label=num.label, where=location),
                     expect="json", required_keys=("verdict", "reason"), tools="none", timeout_sec=90,
                     priority="interactive", consults=0)    # consults=0: consulting the cloud has no number database either, just one more round
    try:
        res = run_agent_fn(task)
    except Exception:
        return "查不到"
    data = res.data if res.ok and isinstance(res.data, dict) else {}
    verdict = str(data.get("verdict") or "").strip()
    if verdict not in VERDICTS or verdict == "查不到":
        return "查不到"
    reason = re.sub(r"\s+", " ", str(data.get("reason") or "")).strip()[:60]
    return f"{verdict}(AI 只看号码猜的:{reason})" if reason else f"{verdict}(AI 只看号码猜的)"
