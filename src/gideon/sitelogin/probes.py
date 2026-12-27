# -*- coding: utf-8 -*-
"""Trial read right after storing a credential: one function per source, registered in `PROBES` (name = `Source.probe`).

Reads a single page, ⛔ writes nothing (no new credential stored elsewhere, no site state changed); the `Probe` result carries no credential value.
Knowledge Planet: reuses the read-only client of `services/deals_watch/zsxq.py` (same signature / headers / failure codes), reading one topics page of the planet in `config/deals.toml` that uses the same secret name.
# Chinese by design: probe details are replied to the family.
"""
from __future__ import annotations

import importlib.util
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .sources import Source

REPO = Path(__file__).resolve().parents[3]
ZSXQ_FILE = REPO / "services" / "deals_watch" / "zsxq.py"
DEALS_TOML = REPO / "config" / "deals.toml"


@dataclass
class Probe:
    ok: bool
    detail: str                    # plain language, ⛔ no values
    expire_in_s: int | None = None  # "seconds left" as the site says (Knowledge Planet response header X-Expire-In)
    items: int = 0
    kind: str = ""                 # failure class: auth = the site rejects this login (pre-store probe refuses to store); others = login is fine or can't tell
    rotated: str = field(default="", repr=False)   # new credential returned during the pre-store probe (rolling renewal): store this one, ⛔ not the about-to-be-replaced old value


def _zsxq_module():
    """Load the planet client by file path (it lives under services/, outside the package path; ⛔ adding the dir to sys.path: it has generic names like `watch`)."""
    name = "gideon_sitelogin_zsxq"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ZSXQ_FILE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def group_for(secret: str, toml_path: Path = DEALS_TOML) -> str:
    """group_id of the first planet in `config/deals.toml` with kind=zsxq using this secret name; none → ""."""
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    for s in raw.get("source") or []:
        if s.get("kind") == "zsxq" and s.get("secret") == secret and s.get("group_id"):
            return str(s["group_id"])
    return ""


def zsxq(src: Source, *, token: str | None = None, module=None, group: str | None = None, client=None) -> Probe:
    """Read one topics page. token given = try that value (**before** storing to the secret table: don't overwrite the current one if rejected); not given = read the stored one (after storing).
    If the planet returns a new credential in the post-store probe (rolling renewal) → write it back as the watcher does (`Client.rotate`), ⛔ never report "connected" while the DB holds the old value.
    `module` / `group` / `client` let tests inject fakes (network sealed)."""
    zs = module or _zsxq_module()
    gid = group if group is not None else group_for(src.secret)
    if not gid:
        return Probe(False, f"deals.toml 里没有用 {src.secret} 的星球,没法试读")
    cl = client or zs.Client(secret=src.secret, **({"get": lambda _n, _t=token: _t, "put": lambda _n, _v: None} if token else {}))
    why_of = {"auth": "星球说登录无效(没登录成功,或取到的不是新登录)", "member": "登录是有效的,但星球说会员不在有效期",
              "sign": "星球的请求签名对不上了(要改代码,不是登录的事)", "secret": "秘密表里读不到刚存的凭证",
              "http": "读不到星球(网络 / 风控)", "format": "星球回的内容认不出帖子(可能改版了),登录本身是被认的"}
    try:
        reply = cl.get(zs.topics_url(gid))
    except zs.ApiError as e:
        return Probe(False, why_of.get(e.kind, "读星球出错"), kind=str(e.kind))
    try:                                   # classify via parse whether accepted or not: a rejected 200 carries a failure code (login invalid / membership expired / signature); only a recognised invalid login counts as auth
        items = zs.parse(reply.body, gid, reply.sha)
    except zs.ApiError as e:
        return Probe(False, why_of.get(e.kind, "星球回的内容认不出帖子(可能改版了),登录本身是被认的"), kind=str(e.kind))
    new = getattr(reply, "new", None) or ""
    if token is not None:
        return Probe(True, f"读到星球 topics 一页({len(items)} 条帖子)", reply.expire_in, len(items), rotated=new)
    if new:
        how = cl.rotate(reply)
        if str(how).startswith("failed"):
            return Probe(False, "读通了,但星球回了新的登录凭证、写回秘密表没成功,库里还是旧的(可能很快失效)", reply.expire_in, len(items), kind="rotate")
    return Probe(True, f"读到星球 topics 一页({len(items)} 条帖子)", reply.expire_in, len(items))


PROBES = {"zsxq": zsxq}
