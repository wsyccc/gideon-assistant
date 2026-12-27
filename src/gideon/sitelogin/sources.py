# -*- coding: utf-8 -*-
"""Source registry: which site, which cookie, which secret name it is stored under, how to probe it.

**Single source of truth**: a new site = one more `Source` in `REGISTRY` (+ its probe function in `probes.PROBES`); intent / fetching / storing / replying all follow the table,
⛔ no parallel path. Only **the one** registered cookie is taken (name and domain must match); other cookie values are never printed, stored or sent to a model.
# Chinese by design: names, aliases and hints are used in replies and parsed from family messages.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    id: str
    name: str                       # plain name used in replies
    aliases: tuple[str, ...]        # what Alex may call it (only a hint for intent; which source is decided by model + code check against the table)
    page: str                       # page opened first in ego (same site, so the browser attaches its cookie)
    cookie_url: str                 # urls parameter of Network.getCookies
    cookie: str                     # only the cookie with this name
    domains: tuple[str, ...]        # the cookie's domain must equal one of these (leading dot ignored)
    secret: str                     # name in the secret table
    value_re: str                   # value shape; mismatch = not stored (⛔ no empty / foreign values into the secret table)
    probe: str                      # probe function name in `probes.PROBES`
    relogin_hint: str = ""          # how to log in again (used in failure replies)


REGISTRY: dict[str, Source] = {
    "zsxq": Source(
        id="zsxq", name="知识星球",
        aliases=("知识星球", "星球", "zsxq", "美卡101", "美卡 101", "美卡"),
        page="https://wx.zsxq.com/", cookie_url="https://wx.zsxq.com/",
        cookie="zsxq_access_token", domains=("zsxq.com", "wx.zsxq.com"),
        secret="deals-zsxq.token", value_re=r"[A-Za-z0-9_-]{20,200}", probe="zsxq",
        relogin_hint="在 friday 的 ego 里打开 wx.zsxq.com 微信扫码登录(登录 30 天固定失效)"),
}


def get(source_id: str) -> Source | None:
    return REGISTRY.get((source_id or "").strip())


def listing() -> str:
    """Source list for the model / replies: `id=name(aliases…)`."""
    return ";".join(f"{s.id}={s.name}({'、'.join(s.aliases)})" for s in REGISTRY.values())


def domain_ok(src: Source, domain: str) -> bool:
    """The cookie's domain (leading dot allowed) is a registered one."""
    d = (domain or "").strip().lower().lstrip(".")
    return d in {x.lower().lstrip(".") for x in src.domains}


def value_ok(src: Source, value: str) -> bool:
    return bool(re.fullmatch(src.value_re, value or ""))
