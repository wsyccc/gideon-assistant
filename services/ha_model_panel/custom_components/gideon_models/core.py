# -*- coding: utf-8 -*-
"""Pure logic of the "Gideon models" panel: builds the page from the model API and usage exporter data, forwards panel changes to the API.

No Home Assistant imports (tests load the file directly); HTTP is the caller-injected `request`. Design doc docs/design/ha-model-panel.md.
Every clickable / selectable control carries the `{op, data}` to send; the frontend only draws and forwards, no criteria of its own; dropdown options all come from the lists the API gives now,
no hard-coded model names. Unreadable = give the reason only, never present old or cached values as current. UI strings are Chinese by design (read by the owner in HA).
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

READ_TIMEOUT_S = 15
WRITE_TIMEOUT_S = 90                      # a change pushes a notice, and switching models fetches lists live (model-panel-api.md)
NEW_DAYS = 14
#: op -> fields allowed to the API (all others dropped; user_id only from HA's logged-in connection)
OPS = {"order": ("level", "engines"), "reset": ("level", "name"), "set": ("name", "model", "effort"),
       "undo": ("id",), "catalog": ()}
OVER_CAP = ("xhigh", "max", "ultra")      # thinking levels above the cap stay out of the dropdown (the API rejects them too)
ENGINE_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "agy", "qwen": "本地 Qwen"}


class Unreachable(Exception):
    """Could not even connect: the request was not sent."""


class Unclear(Exception):
    """Sent (or possibly sent), no complete response."""


# ───────────────────────── time and "new" ─────────────────────────

def _num(value) -> float | None:
    """Numbers from the pool / exporter: finite only (one bad value must not make the whole page unreadable)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)             # a JSON integer can exceed float range
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _dict(value) -> dict:
    """null or another type mixed into pool / exporter data -> treat as absent, never break the whole page."""
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _local(epoch, tz: str) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), ZoneInfo(tz)).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "时间不明"


def _epoch(iso: str) -> float | None:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _when(iso: str, tz: str) -> str:
    at = _epoch(iso)
    return _local(at, tz) if at is not None else "时间不明"


def update_seen(seen: dict, catalogs: dict, now: float) -> tuple[dict, bool]:
    """Record when each model first appeared (for the "new" mark). The first time a provider's whole list is seen is the baseline (0, not new). -> (new table, changed?)."""
    out, changed = dict(seen), False
    for engine, cat in catalogs.items():
        ids = [m.get("id") for m in (cat or {}).get("models", []) if m.get("id")]
        if not ids:
            continue
        known = any(k.startswith(engine + "/") for k in seen)
        for mid in ids:
            key = f"{engine}/{mid}"
            if key not in out:
                out[key], changed = (now if known else 0), True
    return out, changed


def _is_new(seen: dict, engine: str, model: str, now: float) -> bool:
    first = seen.get(f"{engine}/{model}") or 0
    return bool(first) and now - first < NEW_DAYS * 86400


# ───────────────────────── tiers ─────────────────────────

def _act(op: str, **data) -> dict:
    return {"op": op, "data": data}


def _model_control(row: dict, catalog: dict, seen: dict, now: float) -> dict:
    engine, current = row["engine"], row.get("model") or ""
    infos = {m["id"]: m for m in catalog.get("models", [])}

    def label(mid: str) -> str:
        return mid + (" · 新" if _is_new(seen, engine, mid, now) else "")
    options = [{"value": m, "label": label(m)} for m in row.get("choices") or []]
    missing = ""
    if current and current not in [o["value"] for o in options]:
        missing = ("清单里没有,可能已下架" if infos and current not in infos
                   else "清单取不到" if not infos else "清单里有,但这一档选不了")
        options.insert(0, {"value": current, "label": f"{current}({missing})"})
    return {"value": current, "options": options, "field": "model", "warn": missing,
            "action": _act("set", name=row["tier"])}


def _effort_control(row: dict, catalog: dict) -> dict | None:
    info = next((m for m in catalog.get("models", []) if m.get("id") == row.get("model")), None)
    efforts = [e for e in (info or {}).get("efforts") or [] if e not in OVER_CAP]
    current = row.get("effort") or ""
    if not efforts:
        return None                       # the level is part of the model name, or the list doesn't give it
    values = ([current] if current and current not in efforts else []) + efforts
    head = [] if current else [{"value": "", "label": "(未设)"}]
    return {"value": current, "options": head + [{"value": e, "label": e} for e in values], "field": "effort",
            "action": _act("set", name=row["tier"], base_model=row.get("model"))}   # the levels are given for this model


def _order_controls(level: dict) -> tuple[list, list]:
    """-> (current order, each with move up / down / remove; what can still be added)."""
    names = [e["engine"] for e in level["engines"]]
    rows = []

    def order(new: list) -> dict:                     # base = the order when this page was drawn, checked before sending
        return _act("order", level=level["id"], engines=new, base=names)

    for i, name in enumerate(names):
        def moved(j: int) -> dict:
            new = list(names)
            new[i], new[j] = new[j], new[i]
            return order(new)
        rows.append({"engine": name, "label": ENGINE_NAMES.get(name, name),
                     "up": moved(i - 1) if i else None,
                     "down": moved(i + 1) if i + 1 < len(names) else None,
                     "remove": order([n for n in names if n != name]) if len(names) > 1 else None})
    add = [{"label": ENGINE_NAMES.get(n, n), "action": order(names + [n])}
           for n in level.get("choices") or [] if n not in names]
    return rows, add


def _levels(view: dict, seen: dict, now: float) -> list[dict]:
    users: dict[str, list[str]] = {}                 # model group -> tiers using it (change once, all of these change)
    for lv in view["levels"]:
        for e in lv["engines"]:
            users.setdefault(e["tier"], []).append(lv["label"])
    out = []
    for lv in view["levels"]:
        # when all engines set are disabled a temporary default order is shown: moving / removing from it would overwrite the setting, keep only "restore default"
        editable = bool(lv.get("editable"))
        movable = editable and lv["source"] in ("默认", "改过")
        order, add = _order_controls(lv)
        if not movable:
            order = [{**o, "up": None, "down": None, "remove": None} for o in order]
            add = []
        engines = []
        for e in lv["engines"]:
            catalog = view.get("catalogs", {}).get(e["engine"]) or {}
            row = {"engine": e["engine"], "label": ENGINE_NAMES.get(e["engine"], e["engine"]),
                   "text": " ".join(x for x in (e.get("model"), e.get("effort")) if x),
                   "model": None, "effort": None, "reset": None,
                   "shared": [n for n in users.get(e["tier"], []) if n != lv["label"]]}
            if editable and e["engine"] != "qwen":
                row["model"] = _model_control(e, catalog, seen, now)
                row["effort"] = _effort_control(e, catalog)
                row["reset"] = _act("reset", name=e["tier"]) if e.get("overridden") else None
            engines.append(row)
        out.append({"id": lv["id"], "label": lv["label"], "source": lv["source"], "note": lv.get("note") or "",
                    "editable": editable, "order": order, "add": add, "engines": engines,
                    "reset_order": _act("reset", level=lv["id"]) if editable and lv["source"] != "默认" else None,
                    "features": lv.get("features") or []})
    return out


def _chain(engines: list[dict]) -> str:
    return " → ".join(" ".join(x for x in (ENGINE_NAMES.get(e["engine"], e["engine"]),
                                           "" if e["engine"] == "qwen" else e.get("model"), e.get("effort")) if x)
                      for e in engines)


def _groups(view: dict) -> list[dict]:
    """Features grouped by purpose (tier Chinese name), in tier order."""
    ids = {lv["label"]: lv["id"] for lv in view["levels"]}
    groups = {label: [] for label in ids}
    for f in view["features"]:
        groups.setdefault(f["level"], []).append(
            {"label": f["label"], "source": f["source"], "chain": _chain(f["engines"])})
    return [{"level": ids.get(label, ""), "label": label, "rows": rows,
             "changed": sum(r["source"] != "默认" for r in rows)} for label, rows in groups.items() if rows]


def _undo_block(view: dict, tz: str) -> dict | None:
    u = view.get("undo")
    if not u:
        return None
    key = str(u.get("key") or "")
    if key.startswith("order:"):
        labels = {lv["id"]: lv["label"] for lv in view["levels"]}
        what = f"「{labels.get(key[6:], key[6:])}」的顺序"
    else:
        engine, _, purpose = key.partition(".")
        what = f"{ENGINE_NAMES.get(engine, engine)} 的模型({purpose})"
    who = "面板" if str(u.get("by") or "").startswith("alex-ha") else "命令行"
    return {"text": f"{_when(u.get('at'), tz)} 经{who}改了{what}", "action": _act("undo", id=u["id"])}


# ───────────────────────── accounts ─────────────────────────

LOT_NAMES = {"gift": "送的额度", "purchased": "充值", "ai_credits": "AI credits"}
FAMILY_ORDER = ("claude", "codex", "agy", "claude-api", "codex-api", "agy-api")


def _age(seconds: float) -> str:
    """Same bands as the exporter's `age_text` (the studio card's Jinja too), checked by tests."""
    if seconds < 120:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def _windows(entry: dict, now: float, tz: str) -> list[dict]:
    """One account from the exporter's `quota` section -> row. "Used how much / has this window" is the exporter's (the studio card reads the same), only layout here."""
    out = []
    for w in _dicts(entry.get("windows")):
        reset, read = _num(w.get("reset_at")), _num(w.get("read_at"))
        line = ""
        if reset:
            line = f"已于 {_local(reset, tz)} 重置" if reset <= now else f"{_local(reset, tz)} 重置"
        out.append({"label": str(w.get("label") or ""), "text": str(w.get("text") or ""), "reset": line,
                    "read": f"{_age(max(0.0, now - read))}读的" if read else ""})
    return out


def _lots(credits: list, estimated: list | None, now: float, tz: str) -> list[str]:
    """Balance: pool-estimated lots (`credit_lots`, their remaining) first, otherwise the billing reading."""
    out = []
    rows = [{**c, "credit_kind": c.get("kind"), "balance": c.get("remaining"), "status": "active"}
            for c in _dicts(estimated)] or _dicts(credits)
    for c in rows:
        kind, balance, expires = c.get("credit_kind"), _num(c.get("balance")), _num(c.get("expires_at"))
        if kind not in LOT_NAMES or balance is None or c.get("status") != "active":
            continue
        if expires and expires < now:
            continue
        money = f"${balance:g}" if c.get("currency") == "USD" else f"{balance:g}"
        out.append(f"{LOT_NAMES[kind]}剩 {money}" + (f",{_local(expires, tz)} 过期" if expires else ""))
    return out


def _state(pool: dict | None, limits: list, now: float, tz: str) -> tuple[str, str]:
    """-> (wording, ok|warn|off|unknown). Enabled per the pool's `account_list`; accounts it doesn't list are said to be not given."""
    retire = _epoch(pool.get("retire_at")) if pool and pool.get("retire_at") else None
    # same rule as the pool client: scheduled retirement with unreadable time -> look at usable
    stopped = retire <= now if retire is not None else bool(pool and pool.get("retiring") and not pool.get("usable"))
    if pool and (pool.get("enabled") is False or stopped):
        return "停用", "off"
    head = "启用" if pool else "启停号池没给"
    if pool and retire is not None:
        head += f"({_local(retire, tz)} 起停用)"
    if pool and pool.get("login_ok") is False:
        return f"{head},要重新登录", "warn"
    limits = _dicts(limits)
    for lim in limits:
        until = _num(lim.get("until"))
        if lim.get("state") == "rate_limited" and until and until > now:
            return f"{head},限流到 {_local(until, tz)}", "warn"
    for lim in limits:
        if lim.get("state") == "not_logged_in":
            return f"{head},{lim.get('host') or '有台机器'} 上没登录", "warn"
    return head, "ok" if pool else "unknown"


def _family_models(levels: list, engine: str) -> list[str]:
    seen, out = set(), []
    for lv in levels:
        for e in lv["engines"]:
            if e["engine"] == engine and e["tier"] not in seen:
                seen.add(e["tier"])
                out.append(f"{lv['label']}:" + " ".join(x for x in (e.get("model"), e.get("effort")) if x))
    return out


def accounts_block(status: dict, view: dict | None, now: float, tz: str) -> tuple[list[dict], str]:
    """Account quota and enablement (data = usage exporter /status). -> (rows, why unreadable)."""
    board = _dict(status.get("model_accounts"))
    pool = status.get("pool_accounts")
    quota = _dict(status.get("quota"))
    errors = [str(x) for x in (board.get("error"), quota.get("error"), _dict(pool).get("error")) if x]
    if not isinstance(status.get("quota"), dict):
        errors.append("导出器还没给额度数字")
    if pool is None:
        errors.append("导出器还没给启停状态")
    by_id = {f"{a.get('family')}:{a.get('name')}": a for a in _dicts(_dict(pool).get("accounts"))}
    cells, used = _dict(board.get("accounts")), _dict(quota.get("accounts"))
    rows = []
    for aid in sorted(set(by_id) | set(cells) | set(used), key=lambda a: (
            FAMILY_ORDER.index(a.split(":")[0]) if a.split(":")[0] in FAMILY_ORDER else len(FAMILY_ORDER), a)):
        family, _, name = aid.partition(":")
        cell = _dict(cells.get(aid))
        windows, lots = _windows(_dict(used.get(aid)), now, tz), _lots(
            cell.get("credits"), _dict(status.get("credit_lots")).get(aid), now, tz)
        api = family.endswith("-api")
        if api:
            state, kind = "API 付费格", "unknown"
        else:
            state, kind = _state(by_id.get(aid), cell.get("limits"), now, tz)
        rows.append({"id": aid, "family": ENGINE_NAMES.get(family, family), "name": name, "state": state,
                     "state_kind": kind, "windows": windows, "lots": lots,
                     "models": _family_models(view["levels"], family) if view and not api else []})
    return rows, ";".join(dict.fromkeys(errors))[:200]


# ───────────────────────── whole page ─────────────────────────

def build_page(view: dict | None, view_error: str, status: dict | None, status_error: str,
               seen: dict, *, now: float, tz: str) -> dict:
    """`view` = response of API GET /models; unreadable / `live` = False -> no model value on the page."""
    if view is not None and not view.get("live"):
        view, view_error = None, "读不到现值(Gideon 连不上数据库),先不显示,免得把旧值当现值"
    page = {"error": "" if view else view_error or "读不到", "read_at": _local(now, tz), "levels": [], "groups": [],
            "catalogs": [], "undo": None, "refresh": None, "accounts": [], "accounts_error": status_error}
    if view:
        page.update(levels=_levels(view, seen, now), groups=_groups(view), undo=_undo_block(view, tz),
                    refresh=_act("catalog"),
                    catalogs=[{"label": ENGINE_NAMES.get(k, k), "count": len(c.get("models") or []),
                               "at": _when(c.get("fetched_at"), tz) if c.get("fetched_at") else "清单取不到",
                               "note": c.get("note") or ""} for k, c in (view.get("catalogs") or {}).items()])
    if status is not None:
        page["accounts"], page["accounts_error"] = accounts_block(status, view, now, tz)
    return page


# ───────────────────────── read / write ─────────────────────────

async def _get(request, url: str, auth: str) -> tuple[dict | None, str]:
    try:
        code, body = await request("GET", url, {"Authorization": auth}, None, READ_TIMEOUT_S)
    except (Unreachable, Unclear) as e:
        return None, f"读不到:连不上 Gideon 服务器({e})"
    if code != 200 or not isinstance(body, dict):
        why = body.get("error") if isinstance(body, dict) else ""
        return None, f"读不到:服务器回 {code}" + (f"({why})" if why else "")
    return body, ""


async def load(conf: dict, request) -> tuple[dict | None, str, dict | None, str]:
    """Read the model API and usage exporter concurrently; one failing doesn't drag the other. -> (view, reason, status, reason)."""
    (view, ve), (status, se) = await asyncio.gather(
        _get(request, conf["api_url"].rstrip("/") + "/models", conf["api_authorization"]),
        _get(request, conf["usage_url"], conf["usage_authorization"]))
    return view, ve, status, se


def _result(ok: bool, message: str) -> dict:
    return {"ok": ok, "message": message}


def _explain(op: str, code: int, body) -> dict:
    body = body if isinstance(body, dict) else {}
    why = str(body.get("error") or "")
    if code == 200 and body.get("ok") is True:
        if op == "catalog":
            failed = [f"{ENGINE_NAMES.get(k, k)}({v.get('note') or '没刷成'})"
                      for k, v in (body.get("readback") or {}).items() if not v.get("refreshed")]
            return _result(not failed, "清单没刷全:" + ";".join(failed) if failed else "清单已刷新")
        if body.get("superseded"):
            return _result(True, "改了,但读回前又被别处改过,以现在显示的为准")
        return _result(True, "已改,下面是读回的值" if body.get("changed") else "本来就是这个值,没有改动")
    if code in (401, 403):
        return _result(False, "没改:" + ("HA 里存的接口钥匙不对" if code == 401 else why or "只认 Alex 的账号"))
    if code in (400, 404, 409, 413):
        return _result(False, f"没改,后端拒绝:{why or code}")
    return _result(False, why if why.startswith("结果不明") else f"结果不明(服务器回 {code}),看下面现在的值,别急着再点")


async def _moved_elsewhere(conf: dict, request, op: str, data: dict) -> str:
    """Reordering sends the whole list, thinking levels are for the model at draw time: if changed elsewhere after drawing -> don't send (the API has no version, so read once before sending)."""
    view, error = await _get(request, conf["api_url"].rstrip("/") + "/models", conf["api_authorization"])
    if not view or not view.get("live"):
        return "没改:读不到现在的值" + (f"({error})" if error else "")
    levels = view.get("levels", [])
    if op == "order":
        now = next((lv for lv in levels if lv.get("id") == data.get("level")), None)
        same = now is not None and [e["engine"] for e in now["engines"]] == data["base"]
        return "" if same else "没改:这一档的顺序刚在别处改过,看下面现在的再点"
    models = {e.get("model") for lv in levels for e in lv["engines"] if e["tier"] == data.get("name")}
    return "" if models == {data["base_model"]} else "没改:这一项的模型刚在别处换过,看下面现在的再选"


async def change(conf: dict, request, op: str, data, user_id: str) -> dict:
    """One panel change -> `{ok, message}`. Sent once, no retry; whether it worked is judged by the values read again."""
    if op not in OPS or not isinstance(data, dict):
        return _result(False, "没改:不认识的操作")
    body = {k: data[k] for k in OPS[op] if k in data}
    body["user_id"] = user_id
    if (op == "order" and "base" in data) or (op == "set" and "base_model" in data):
        if stale := await _moved_elsewhere(conf, request, op, data):
            return _result(False, stale)
    try:
        code, reply = await request("POST", f"{conf['api_url'].rstrip('/')}/models/{op}",
                                    {"Authorization": conf["api_authorization"]}, body, WRITE_TIMEOUT_S)
    except Unreachable as e:
        return _result(False, f"没改:连不上 Gideon 服务器({e})")
    except Unclear as e:
        return _result(False, f"结果不明({e}):看下面现在的值,别急着再点")
    return _explain(op, code, reply)
