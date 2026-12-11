# -*- coding: utf-8 -*-
"""Outbound privacy gate and Marketplace pickup address.
The copy-style prompt, hit-category labels (reported to the owner) and Chinese address patterns below are Chinese by design."""
from __future__ import annotations

import re
import tomllib
import unicodedata

from ..config import REPO_ROOT, config_dir

COPY_STYLE = ("按 Marketplace 卖货口吻写,简短有力。用照片和原话支持的事实突出卖点、适用场景和性价比,不编造参数,"
              "不猜品牌型号。缺失信息直接省略,不要填 unknown、not sure、N/A 或品牌型号不详。")
_STREET = r"(?:st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|way|court|crt|ct|lane|ln|crescent|cres|place|pl|hwy)"
PATTERNS = {
    "门牌街道": re.compile(rf"(?<![A-Za-z0-9])\d{{1,6}}[A-Za-z]?\s+(?:[NSEW]\.?\s+)?[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){{0,2}}\s+{_STREET}(?![A-Za-z0-9])\.?", re.I),
    "邮编": re.compile(r"\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]\s?\d[ABCEGHJ-NPRSTV-Z]\d\b", re.I),
    "单元号": re.compile(r"\b(?:apt\.?|apartment|unit|suite)\s*#?\s*\d+[a-z]?\b|#\s*\d+[a-z]?(?=\s*(?:,|at\b))", re.I),
    "电话": re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)|(?<![\w])(?:1?[2-9]\d{2}[2-9]\d{6}|1[3-9]\d{9})(?!\w)"),
    "邮箱": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "在家": re.compile(r"\b(?:my|our)\s+(?:home|house|place|apartment|condo)\b|\bcome\s+to\s+(?:my|our)\b|\bat\s+home\b|我家|在家|上门|家里", re.I),
    "街道中文": re.compile(r"\d+\s*(?:号|弄|栋|幢|单元|室)|[路街道]\d+号"),
}


_MISSING = re.compile(r"\b(?:unknown|not[\s-]+(?:sure|known|specified|available|applicable|provided)|"
                      r"unidentified|unspecified|n\s*[/.-]\s*a)\b|不详|未知|不确定|未提供|未注明", re.I)
DEAL_PICKUP = "成交地址"


def _pickup_config() -> dict:
    path = config_dir() / "idle.toml"
    if not path.is_file():
        path = REPO_ROOT / "config" / path.name
    return tomllib.loads(path.read_text(encoding="utf-8"))


def deal_pickup() -> str:
    return _configured_deal_pickup(_pickup_config())


def _configured_deal_pickup(cfg: dict) -> str:
    address = (cfg.get("deal_pickup") or cfg.get("pickup_address") or "").strip().rstrip(".")
    if not address:
        raise ValueError("missing deal pickup address")
    return address


def public_pickup() -> str:
    cfg = _pickup_config()
    _, comma, city = _configured_deal_pickup(cfg).rpartition(",")
    landmark = cfg.get("public_pickup", "").strip().rstrip(".")
    return ", ".join(filter(None, (landmark, city.strip() if comma else ""))) or "the pickup area"


def pickup_line(draft: dict | None = None) -> str:
    address = (draft or {}).get("pickup_override")
    if address and not has_deal_pickup(address):
        return f"Pickup at {address.rstrip('.')}."
    return f"Pickup near {public_pickup()}."


def pickup_fields(draft: dict | None = None) -> dict:
    line = pickup_line(draft)
    place = line.removesuffix(".")
    if place.startswith("Pickup near "):
        place = place.removeprefix("Pickup near ") + " 附近"
    else:
        place = place.removeprefix("Pickup at ")
    return {"pickup_en": line, "pickup_zh": f"取货地点：{place}"}


def literal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def contains(text: str, value: str) -> bool:
    return bool(value and re.search(rf"(?<![a-z0-9]){re.escape(literal(value))}(?![a-z0-9])", literal(text)))


def same_address(a: str, b: str) -> bool:
    return literal(a.replace(",", " ").rstrip(".")) == literal(b.replace(",", " ").rstrip("."))


def missing_information(text: str) -> list[str]:
    return [m.group() for m in _MISSING.finditer(text)]


def _deal_pattern(address: str) -> re.Pattern:
    """Match the actual street address in its half-width original, abbreviated forms, and forms omitting the city."""
    street, _, city = address.partition(",")
    parts = re.split(r"\s+", street.strip().rstrip("."))
    civic = len(parts) >= 3 and re.fullmatch(_STREET, parts[-1], re.I)
    gap = r"[\s,./*_`~\-‐-—]*"
    core = gap.join(map(re.escape, parts[:-1] if civic else parts))
    suffix = rf"(?:{gap}{_STREET}\b|\b)" if civic else r"\b"
    locality = rf"(?:{gap}" + gap.join(map(re.escape, city.split())) + r"\b)?" if city.strip() else ""
    return re.compile(r"(?<![a-z0-9])" + core + suffix + locality, re.I)


def _deal_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def has_deal_pickup(text: str) -> bool:
    return bool(_deal_pattern(deal_pickup()).search(_deal_text(text)))


def hide_deal_pickup(text: str, replacement: str = "[成交地址已隐藏]") -> str:
    pattern = _deal_pattern(deal_pickup())
    if text.isascii():
        return pattern.sub(lambda _: replacement, text)
    converted = [_deal_text(char) for char in text]
    matches = list(pattern.finditer("".join(converted)))
    if not matches:
        return text
    offsets = [i for i, chunk in enumerate(converted) for _ in chunk]
    for match in reversed(matches):
        start, end = offsets[match.start()], offsets[match.end() - 1] + 1
        text = text[:start] + replacement + text[end:]
    return text


def findings(text: str, extra_names: tuple[str, ...] = (), *, approved_pickup: str = "") -> list[tuple[str, str]]:
    """The exception covers only one full address identical to the approved snapshot."""
    address = deal_pickup()
    normalized = _deal_text(text)
    private = list(_deal_pattern(address).finditer(normalized))
    span = None
    if (approved_pickup and approved_pickup == address and len(private) == 1 and private[0].group() == address
            and (match := _deal_pattern(address).search(text)) and match.group() == address):
        if (not re.search(r"\b\d+[a-z]?\s*[/\-–—]\s*$", text[:match.start()], re.I)
                and not re.match(r"[\s,]*#\s*\d|[\w/-]", text[match.end():])):
            span = match.span()
    hits = [(k, m.group().rstrip(".") if k == "门牌街道" else m.group())
            for k, rx in PATTERNS.items() for m in rx.finditer(text)
            if not (k == "门牌街道" and span and span[0] <= m.start() and m.end() - m.group().endswith(".") <= span[1])]
    if not span:
        hits.extend((DEAL_PICKUP, match.group()) for match in private)
    for n in extra_names:
        n = n.strip()
        if n:
            hits.extend(("家人名", m.group()) for m in re.finditer(rf"(?<![A-Za-z]){re.escape(n)}(?![A-Za-z])", text, re.I))
    return hits


def check(text: str, extra_names: tuple[str, ...] = (), *, allowed=(), approved_pickup: str = "") -> list[str]:
    return list(dict.fromkeys(k for k, value in findings(text or "", extra_names, approved_pickup=approved_pickup)
                              if k == DEAL_PICKUP or (k, literal(value)) not in allowed))
