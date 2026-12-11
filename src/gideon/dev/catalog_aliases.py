# -*- coding: utf-8 -*-
"""Chinese query words → weighted English / category synonyms. Catalog items (HA integrations, DSM packages…) are
mostly English product names or category slugs, while Alex usually asks in Chinese (「特斯拉电量」, "Tesla battery level"). This is not
tokenization: the query is substring-scanned against the two tables below (Chinese has no spaces and word
segmentation needs a dictionary; substring scanning is enough and easy to maintain — add entries anytime without
touching callers).

**Why weights**: 「电量」 (charge level) expands into four generic terms battery/power/energy/soc. Many HA items about energy but
unrelated to Tesla (UPS, solar inverters…) match two of them and would tie on "matched term count" with the real
Tesla item (which matches "tesla" + "energy"); ties then sort by status / expert / name, and alphabetically earlier
generic items hide the Tesla item. Brand terms (what the user explicitly named) must weigh far more than generic
concept terms; `search()` ranks by summed weight, not by match count.

The alias tables are matched against Chinese user questions, so their keys stay Chinese by design.
"""
from __future__ import annotations

#: The raw query / whitespace tokens — what the user typed. High weight, but below brand terms so exact brand hits win.
RAW_WEIGHT = 2
TOKEN_WEIGHT = 2
#: Brand words expand only to the brand itself (plus same-brand third-party integrations without the brand in their
#: name, e.g. teslemetry/tessie). High weight: few rows match, and a match is almost certainly what the user wants.
BRAND_WEIGHT = 8
#: Concept words (lights, battery level…) expand to several synonyms that match broadly. Low weight: only a fallback
#: for "no brand, just a type" queries; their summed score must never beat one exact brand hit.
CONCEPT_WEIGHT = 1

BRAND_ALIASES: dict[str, tuple[str, ...]] = {
    "特斯拉": ("tesla", "teslemetry", "tessie"),
    "小米": ("xiaomi", "mi"),
    "苹果": ("apple", "icloud", "homekit"),
    "谷歌": ("google", "nest"),
    "飞利浦": ("philips", "hue"),
}

CONCEPT_ALIASES: dict[str, tuple[str, ...]] = {
    # Energy / battery
    "电量": ("battery", "power", "energy", "soc"),
    "电池": ("battery",),
    "充电": ("charging", "charger", "ev_charging"),
    "太阳能": ("solar",),
    "新能源": ("energy", "solar", "evs"),
    # Home device categories
    "灯光": ("light", "lighting"),
    "开关": ("switch",),
    "温控": ("climate", "thermostat"),
    "空调": ("climate", "air_conditioning"),
    "摄像头": ("camera",),
    "监控": ("camera", "surveillance"),
    "门锁": ("lock",),
    "传感器": ("sensor",),
    "音箱": ("speaker", "media_player"),
    "电视": ("tv", "media_player"),
    "扫地机器人": ("vacuum", "robot"),
    "吸尘器": ("vacuum",),
    "洗衣机": ("washer", "laundry"),
    "冰箱": ("fridge", "refrigerator"),
    "空气净化": ("air_purifier", "air_purifiers_humidifiers"),
    "路由器": ("router", "network"),
    "天气": ("weather",),
    "割草机": ("mower", "lawn_mower"),
    "漏水": ("water_leak", "leak"),
    "烟雾报警": ("smoke",),
    "汽车": ("car", "vehicle", "cars_evs"),
    "车": ("car", "vehicle", "cars_evs"),
}


def expand(raw: str) -> list[tuple[str, int]]:
    """→ [(term, weight), …] sorted by term; empty input → []. A term reached by several paths (e.g. the raw word
    is also an alias expansion) takes the highest weight, not the sum — summing would reward fragmenting the query
    and lose the signal of which term matters most."""
    raw = (raw or "").strip()
    if not raw:
        return []
    weight: dict[str, int] = {}

    def bump(term: str, w: int) -> None:
        if term and w > weight.get(term, 0):
            weight[term] = w

    bump(raw, RAW_WEIGHT)
    for tok in raw.split():
        bump(tok, TOKEN_WEIGHT)
    for zh, ens in BRAND_ALIASES.items():
        if zh in raw:
            for en in ens:
                bump(en, BRAND_WEIGHT)
    for zh, ens in CONCEPT_ALIASES.items():
        if zh in raw:
            for en in ens:
                bump(en, CONCEPT_WEIGHT)
    return sorted(weight.items())
