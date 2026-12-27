# -*- coding: utf-8 -*-
"""The "what Gideon can do" catalog: generated from config and injected by code into every Qwen call (⛔ not left to
a prompt).

- `render(...)`: short catalog (≤ `LIMIT` chars) from capabilities / services / datasources TOML + secret-table
  **names** (⛔ never values); `detail(item)` backs the model tool `gideon_catalog_detail`.
- `inject(messages)`: merges it into the system message, idempotent via `MARK`; `LocalLLM.chat` always calls it, so
  every Qwen entry point carries it (locked by `tests/test_capcatalog.py`).
- Gap pre-check: `gap_hit` (data-source keywords) / `asks_stored_credential` (asking Alex for a stored credential).
  A hit sends the agent back to existing tools instead of proposing a gap.
- Secret names: NAS secret table, cached at `<state dir>/catalog/secret-names.json` (TTL 6h, stale cache on failure).
- `docs/generated/gideon-catalog.md` holds the config part only (gen drift gate); runtime adds secret names.

Catalog / prompt text (MARK, headers, `detail()`, `NO_TOOLS`, `hit_message`, tool schema) is Chinese by design: a
runtime prompt for the family-facing model wrapping Chinese config titles. `CRED_WORDS` matches Chinese text.
"""
from __future__ import annotations

import json
import os
import re
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..config import REPO_ROOT

MARK = "【Gideon 能力目录】"
LIMIT = 5400                      # total catalog char limit (English one-liners run longer; raised from 2K when the capability section became "all capabilities + one-liner")
DETAIL_TOOL = "gideon_catalog_detail"
SECRET_TTL_S = 6 * 3600
SECRET_FAIL_RETRY_S = 600         # retry delay after a failed name fetch (do not hit the DB on every chat)
CRED_WORDS = ("凭据", "密码", "口令", "账号", "帐号", "账户", "token", "Token", "TOKEN", "api key", "API key", "API Key", "登录信息",
              "登录凭", "密钥", "授权信息", "credential", "Credential", "password", "login")


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    how: str
    keywords: tuple[str, ...]
    secrets: tuple[str, ...] = ()
    services: tuple[str, ...] = ()


def load_sources(config_dir: Path | None = None) -> tuple[Source, ...]:
    p = (config_dir or REPO_ROOT / "config") / "datasources.toml"
    raw = tomllib.loads(p.read_text(encoding="utf-8")).get("source", [])
    return tuple(Source(r["id"], r["title"], r.get("how", ""), tuple(r.get("keywords", ())),
                        tuple(r.get("secrets", ())), tuple(r.get("services", ()))) for r in raw)


def load_services(config_dir: Path | None = None) -> list[dict]:
    p = (config_dir or REPO_ROOT / "config") / "services.toml"
    return [{"id": r["id"], "title": r.get("title", ""), "host": r.get("host", ""), "kind": r.get("kind", "")}
            for r in tomllib.loads(p.read_text(encoding="utf-8")).get("service", [])]


def _short(title: str, n: int = 2) -> str:
    """First n chars of the title's first segment (legacy format; the catalog now uses the usage card's one-liner)."""
    return re.split(r"[(:(:,,;;]", title, maxsplit=1)[0].strip()[:n].strip()


def _group_ids(ids: list[str]) -> str:
    """Merge service ids sharing a first segment into `prefix-{a|b}` (first-seen order) to save space.
    The prefix is the group's longest common dash-delimited prefix; single-member groups are output as-is."""
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(i.split("-", 1)[0], []).append(i)
    out = []
    for g in groups.values():
        if len(g) == 1:
            out.append(g[0])
            continue
        parts = [x.split("-") for x in g]
        n = 0
        while all(len(p) > n + 1 for p in parts) and len({p[n] for p in parts}) == 1:
            n += 1
        pre = "-".join(parts[0][:n]) + "-"
        out.append(pre + "{" + "|".join(x[len(pre):] for x in g) + "}")
    return "、".join(out)


def _oneline(c, cards: dict | None) -> str:
    if cards is None:
        from .. import usagecards as U
        return U.oneline(c)
    card = cards.get(c.id)
    one = (card.fields.get("Summary") if card is not None else "") or re.split(r"[(:(:;;]", c.title, maxsplit=1)[0]
    return one.strip()[:60]


def index_lines(caps, cards: dict | None = None) -> list[str]:
    """Capability index: every capability with its usage card's one-liner, one line per prefix
    `- prefix.a=one-liner;b=one-liner` (first-seen order). ⛔ Never drops a capability (`expand_caps` is the
    inverse; tests check 100% coverage with it). cards=None = read the repo's cards at runtime."""
    groups: dict[str, list] = {}
    for c in caps:
        groups.setdefault(c.id.split(".", 1)[0], []).append(c)
    out = []
    for pre, g in groups.items():
        if len(g) == 1 or any("." not in c.id for c in g):
            out += [f"- {c.id}={_oneline(c, cards)}" for c in g]
            continue
        out.append(f"- {pre}." + ";".join(f"{c.id.split('.', 1)[1]}={_oneline(c, cards)}" for c in g))
    return out


def expand_caps(text: str) -> set[str]:
    """Catalog index section → full set of capability ids (inverse of `index_lines`; for tests and humans)."""
    ids: set[str] = set()
    on = False
    for ln in text.splitlines():
        if ln.startswith("能力索引("):
            on = True
            continue
        if not on:
            continue
        if not ln.startswith("- "):
            break
        head, _, rest = ln[2:].partition("=")
        if head.endswith(".") or "." not in head:
            continue
        first = head
        ids.add(first)
        pre = first.split(".", 1)[0]
        for part in rest.split(";")[1:]:
            sub = part.split("=", 1)[0]
            if "=" in part and sub:
                ids.add(f"{pre}.{sub}")
    return ids


def render(reg, sources, services, secret_names: list[str] | None = None, cards: dict | None = None) -> str:
    """→ catalog text. secret_names=None = no secret section (generated file); [] = list unavailable.
    cards = {capability id: usagecards.Card} (None = read the repo at runtime)."""
    caps = [c for c in reg.capabilities if c.status == "enabled"]
    lines = [MARK + "(代码生成;判「缺能力」前先对照,有对应的先用现有工具查,⛔ 别向 Alex 要已存凭据;⛔ 没把相关能力都试过不许说不知道)",
             f"能力索引({len(caps)} 个,`a.b=说明;c=说明` = a.b、a.c;用到哪个,系统会先给你它的使用卡,也可调 {DETAIL_TOOL} 看整张卡):",
             *index_lines(caps, cards),
             f"监看服务({len(services)},a-{{b|c}}=a-b、a-c):" + _group_ids([s["id"] for s in services]),
             "数据源:" + ";".join(f"{s.id}={s.title.split('(')[0]}" for s in sources)]
    if secret_names is not None:
        lines.append("已存凭据名(只列名,值不给你):" + ("、".join(secret_names) if secret_names else "(名单暂不可读)"))
    lines.append(f"要详情调工具 {DETAIL_TOOL}(item=能力 / 服务 / 数据源 id)。")
    return "\n".join(lines)


def detail(item: str, reg, sources, services, secret_names: list[str] | None = None) -> str:
    item = (item or "").strip()
    c = reg.capability(item)
    if c is not None:
        ps = "、".join(f"{p.name}{'' if p.required else '?'}:{p.type}" for p in c.params) or "无参数"
        from .. import usagecards as U
        card = U.card_text(c.id)
        return (f"能力 {c.id}[{c.status}/{c.kind}] {c.title};参数:{ps}" + (f";备注:{c.note}" if c.note else "")
                + (f"\n{U.MARK}\n{card}" if card else ""))
    for s in services:
        if s["id"] == item:
            return f"监看服务 {s['id']}(跑在 {s['host']},{s['kind']}):{s['title']}"
    for s in sources:
        if s.id == item:
            sec = [n for n in (secret_names or []) if any(n.startswith(p) for p in s.secrets)]
            return (f"数据源 {s.id}:{s.title}\n查法:{s.how}\n采集服务:{'、'.join(s.services) or '无'}"
                    + (f"\n已存凭据名:{'、'.join(sec or list(s.secrets))}(⛔ 不用向 Alex 要)" if s.secrets else ""))
    return f"目录里没有 {item!r}。可选:" + "、".join([c.id for c in reg.capabilities if c.status == "enabled"] + [s["id"] for s in services] + [s.id for s in sources])


# ---------------------------------------------------------------- secret names (names only, never values)

def _state_dir() -> Path:
    return Path(os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon"))


def _names_from_db() -> list[str]:
    from .. import secretstore
    return secretstore.load_store().names()


def secret_names(*, fetch=_names_from_db, now: float | None = None, cache: Path | None = None) -> list[str]:
    """DB → local cache (TTL) → names; on failure use the old cache, else []. ⛔ No exception may break a Qwen call."""
    now = time.time() if now is None else now
    cache = cache or _state_dir() / "catalog" / "secret-names.json"
    try:
        d = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    names = [n for n in d.get("names", []) if isinstance(n, str)]
    fresh = now - float(d.get("at", 0)) < SECRET_TTL_S
    if names and fresh or now - float(d.get("failed_at", 0)) < SECRET_FAIL_RETRY_S:
        return names
    try:
        names = sorted(str(n) for n in fetch())
        out = {"at": now, "names": names}
    except Exception:  # noqa: BLE001
        out = {"at": d.get("at", 0), "names": names, "failed_at": now}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(out), encoding="utf-8")
        tmp.replace(cache)
    except OSError:
        pass
    return out["names"]


# ---------------------------------------------------------------- runtime catalog + injection

_CACHE: dict = {}


def _loaded():
    if "x" not in _CACHE:
        from ..config import registry
        _CACHE["x"] = (registry(), load_sources(), load_services())
    return _CACHE["x"]


def catalog_text() -> str:
    reg, sources, services = _loaded()
    return render(reg, sources, services, secret_names())[:LIMIT + 400]


def detail_tool(args: dict) -> str:
    reg, sources, services = _loaded()
    return detail(str(args.get("item", "")), reg, sources, services, secret_names())


# Tool schema shown to the local model (Chinese by design, like the catalog prompt).
DETAIL_SPEC = {"type": "function", "function": {
    "name": DETAIL_TOOL,
    "description": "[gideon/read] 查「Gideon 能做什么」目录里某一项的详情(能力参数 / 服务做什么 / 数据源怎么查、缓存在哪、凭据是否已存)。只读。",
    "parameters": {"type": "object", "properties": {"item": {"type": "string", "description": "能力 id / 服务 id / 数据源 id"}},
                   "required": ["item"], "additionalProperties": False}}}


#: Appended after the catalog when a call has no tools. The catalog mentions calling gideon_catalog_detail, and a small
#: local model in tool-less summarisation tasks would then emit `<tool_call>…` in its answer, fail validation and
#: escalate to the cloud for nothing; this line fixes it. Added by code based on whether tools are empty, ⛔ not by
#: per-call-site prompts.
NO_TOOLS = ("【本次调用没有工具】上面的目录只是背景:⛔ 不要输出任何工具调用(<tool_call>、" + DETAIL_TOOL
            + " 等这次都调不了),直接按要求的格式作答。")


def _sys_with(messages: list[dict], s: str) -> int | None:
    """Index of the first system message containing s. ⛔ System only: a user message quoting the marker / ban does not count."""
    return next((i for i, m in enumerate(messages)
                 if m.get("role") == "system" and isinstance(m.get("content"), str) and s in m["content"]), None)


def inject(messages: list[dict], text: str | None = None, *, tools: bool = True) -> list[dict]:
    """Merge the catalog into the system message (insert one first if absent). Idempotent; does not mutate the input.
    Failing to build the catalog must not break the call. `tools=False` (no tools this call) → append `NO_TOOLS` after
    the catalog message (also idempotent); `tools=True` removes a `NO_TOOLS` left by a previous round (the same
    message list reused with tools — ⛔ the stale ban must not keep applying)."""
    try:
        text = text if text is not None else catalog_text()
    except Exception:  # noqa: BLE001
        text = None                     # catalog unavailable: add none, but still remove a stale ban when tools are given
    out = messages
    if text is not None and _sys_with(messages, MARK) is None:
        if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
            out = [{**messages[0], "content": messages[0]["content"] + "\n\n" + text}, *messages[1:]]
        else:
            out = [{"role": "system", "content": text}, *messages]
    j = _sys_with(out, NO_TOOLS)
    if tools:
        if j is None:
            return out
        return [*out[:j], {**out[j], "content": out[j]["content"].replace("\n\n" + NO_TOOLS, "").replace(NO_TOOLS, "")}, *out[j + 1:]]
    i = _sys_with(out, MARK)
    if j is not None or i is None:      # already added, or no catalog merged (custom text without MARK) = nothing says "call a tool"
        return out
    return [*out[:i], {**out[i], "content": out[i]["content"] + "\n\n" + NO_TOOLS}, *out[i + 1:]]


# ---------------------------------------------------------------- gap pre-check

def gap_hit(*texts: str, sources=None) -> list[Source]:
    """Data sources whose keywords (case-insensitive substrings) occur in the question / gap text. A hit means an existing source may suffice: look first."""
    blob = " ".join(t or "" for t in texts).lower()
    srcs = sources if sources is not None else _loaded()[1]
    return [s for s in srcs if any(k.lower() in blob for k in s.keywords)]


def asks_stored_credential(*texts: str, sources=None) -> list[Source]:
    """If the text asks for credentials / login info and the matched sources already have stored credentials (secrets prefix in config) → those sources; else []."""
    blob = " ".join(t or "" for t in texts)
    if not any(w in blob for w in CRED_WORDS):
        return []
    return [s for s in gap_hit(blob, sources=sources) if s.secrets]


def hit_message(hits: list[Source]) -> str:
    return ("目录比对:" + ";".join(f"{s.id}({s.title.split('(')[0]})→ {s.how}" for s in hits)
            + "。这些数据源已经存在:先用现有工具 / 证据查(详情调 " + DETAIL_TOOL + "),查过仍确实没有再报缺口;⛔ 不得向 Alex 要已存的凭据。")
