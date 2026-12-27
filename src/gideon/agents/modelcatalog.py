# -*- coding: utf-8 -*-
"""The models each vendor account can really use right now + the checks before writing model settings. Manual docs/design/model-panel.md.

List sources (⛔ never hard-coded in the repo): claude = the subscription's models endpoint, codex = `codex debug models`, agy = `agy models` (each in its backend module).
Every fetch is stored in the NAS `gideon.model_catalog` (machines without a vendor CLI / the HA read API use the stored copy); fetch failure uses the previous one with the reason;
neither available → ⛔ no changes allowed (better unchangeable than writing a model name that doesn't exist).

Error messages and notes stay Chinese by design: the owner reads them on the model panel (see `modelprefs.PrefError`).
"""
from __future__ import annotations

import json
import time

from . import modeltiers as MT
from .modelprefs import ENGINE_LABELS, ModelPrefs, PrefError

ENGINES = ("claude", "codex", "agy")
#: start of `note` when the list was fetched but not stored (a store timeout counts too = may be stored)
NOT_STORED = "清单没存进库"
#: minimum context for the long-session tier (dev sessions read the read pack + change code)
LONG_CONTEXT = 200_000
#: tier → required capabilities; rejected only if the list **explicitly** says unsupported (the agy list has no capability fields)
NEEDS = {"default": ("vision",), "review": (), "dev": ("vision", "long"), "doctor": ()}
TICKET_SUFFIXES = tuple(f"-{e}" for e in ("low", "medium", "high"))


def fetch(engine: str) -> list[dict]:
    """Fetch one vendor's list now; raises ValueError if it can't."""
    if engine == "claude":
        from .claude import list_models
    elif engine == "codex":
        from .codex import list_models
    elif engine == "agy":
        from .agy import list_models
    else:
        raise ValueError(f"没有 {engine} 的模型清单")
    return list_models()


def selectable(models: list[dict], engine: str) -> list[dict]:
    """What may go in the dropdown: drop disabled ones (astra), names carrying an above-ceiling tier (-xhigh / -max), and ones a pool ticket can't give a thinking tier. Pure function."""
    return [m for m in models if not MT.check_cloud_model_allowed(m.get("id", ""))
            and not str(m.get("id", "")).lower().endswith(("-xhigh", "-max")) and _carries_effort(engine, m)]


def unmet(info: dict, tier: str) -> str:
    """Which capability this tier needs that the model lacks → reason; all present (or the list doesn't say) → empty string. Pure function."""
    needs = NEEDS.get(tier, ())
    if "vision" in needs and info.get("vision") is False:
        return "不能看图,这一档有要识图的功能"
    if "long" in needs and info.get("context") and info["context"] < LONG_CONTEXT:
        return f"上下文只有 {info['context']},写代码这一档要 {LONG_CONTEXT} 以上"
    return ""


def choices(models: list[dict], engine: str, tier: str) -> list[str]:
    """Model names selectable in this tier's dropdown: the same criteria `Catalog.check` lets through. Pure function."""
    return [m["id"] for m in selectable(models, engine) if not unmet(m, tier)]


def _carries_effort(engine: str, info: dict) -> bool:
    """A pool ticket is "model + thinking tier": agy's tier is in the name, other vendors need the list to say it's supported, else ticket and reality disagree."""
    if engine == "agy":        # the pool hands claude-* / gpt-* to other vendors by model name, an agy ticket would be rejected (poolagy "not an agy account")
        low = str(info.get("id", "")).lower()
        return low.endswith(TICKET_SUFFIXES) and not low.startswith(("claude-", "gpt-"))
    return bool(info.get("efforts"))


class Catalog:
    def __init__(self, prefs: ModelPrefs | None = None, *, fetch_fn=fetch):
        self.prefs = prefs or ModelPrefs()
        self.fetch = fetch_fn

    def snapshot(self, engine: str) -> dict | None:
        """The stored copy {models, fetched_at, by}; none / unreadable → None."""
        from ..dev import backlogdb as BD
        try:
            conn = self.prefs.tiers._conn()
            if conn is None:
                return None
            pg, schema, _ = conn
            raw = pg.run(f"SELECT to_jsonb(r) FROM (SELECT models, fetched_by AS by, to_char(fetched_at AT TIME ZONE 'UTC', "
                         f"'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS fetched_at FROM {schema}.model_catalog "
                         f"WHERE engine = {BD.lit(engine)}) r;")
            return json.loads(raw) if raw.strip() else None
        except (BD.DbError, ValueError, OSError):
            return None

    def _store(self, engine: str, models: list[dict]) -> str:
        """Store → empty string = stored, otherwise the reason (the list still works, other machines just don't see it)."""
        from ..dev import backlogdb as BD
        try:
            pg, schema, host = self.prefs.require_db()
            pg.run(f"INSERT INTO {schema}.model_catalog (engine, models, fetched_by) VALUES ({BD.lit(engine)}, "
                   f"{BD.lit(json.dumps(models, ensure_ascii=False))}::jsonb, {BD.lit(host)}) ON CONFLICT (engine) "
                   f"DO UPDATE SET models = EXCLUDED.models, fetched_by = EXCLUDED.fetched_by, fetched_at = now();")
        except (PrefError, BD.DbError, OSError) as e:
            return f"{NOT_STORED}({str(e)[:100]})"
        return ""

    def get(self, engine: str, *, refresh: bool = True) -> dict:
        """→ {models, fetched_at, note}. refresh: fetch first, store on success; on failure use the stored copy and explain in note."""
        why = ""
        if refresh:
            try:
                models = self.fetch(engine)
                if not models:
                    raise ValueError(f"{ENGINE_LABELS.get(engine, engine)} 模型清单是空的")
            except ValueError as e:
                why = str(e)[:160]
            else:
                return {"models": models, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "note": self._store(engine, models)}
        snap = self.snapshot(engine)
        if snap:
            return {"models": snap["models"], "fetched_at": snap["fetched_at"],
                    "note": f"{why},用 {snap['fetched_at']} 取到的那份" if why else ""}
        return {"models": [], "fetched_at": "", "note": f"清单取不到({why or '库里还没有'})"}

    def check(self, engine: str, tier: str, model: str, effort: str | None, prefer: str = "") -> str:
        """May this tier use this model / thinking tier → the tier to actually write; raises PrefError if not. `effort=None` = unspecified: keep the previous
        tier (`prefer`) if the new model supports it, otherwise pick one for the model."""
        label = ENGINE_LABELS.get(engine, engine)
        low = model.strip().lower()
        if bad := MT.check_cloud_model_allowed(model):
            raise PrefError(bad)
        if low.endswith(("-xhigh", "-max")) or (effort or "").lower() in MT.ABOVE_CLOUD_CEILING:
            raise PrefError(f"云端思考档最高 {MT.CLOUD_EFFORT_CEILING},⛔ 不许 xhigh / max")
        got = self.get(engine)
        can_pick = selectable(got["models"], engine)
        info = next((m for m in can_pick if m.get("id") == model), None)
        if info is None:
            if not got["models"]:
                raise PrefError(f"{label} {got['note']},⛔ 不在不知道有什么的情况下改模型")
            raise PrefError(f"{label} 没有能用的 {model!r}(不在清单里,或带不了思考档;能选:{'、'.join(m['id'] for m in can_pick)})")
        if why := unmet(info, tier):
            raise PrefError(f"{model} {why}")
        return _fit_effort(engine, info, effort, prefer)


def _fit_effort(engine: str, info: dict, effort: str | None, prefer: str = "") -> str:
    """Pick a thinking tier the model supports. ⛔ none for agy names that carry their tier (agy rejects a duplicate --effort). Pure function."""
    if engine == "agy":
        if effort:
            raise PrefError(f"{info['id']} 的思考档写在名字里,⛔ 另设(换一个名字里带想要那档的模型)")
        return ""
    can = info["efforts"]
    if effort:
        if effort not in can:
            raise PrefError(f"{info['id']} 不支持思考档 {effort!r}(可选:{'、'.join(can)})")
        return effort
    if prefer in can:
        return prefer
    return MT.CLOUD_EFFORT_CEILING if MT.CLOUD_EFFORT_CEILING in can else can[-1]


def set_model(name: str, *, model: str | None = None, effort: str | None = None, actor: str = "",
              catalog: Catalog | None = None, notify=None) -> tuple:
    """Change one tier's model / thinking tier (checked against the list) → (old, new). qwen tiers have no cloud list, written per the tier-table rules."""
    cat = catalog or Catalog()
    tiers = cat.prefs.tiers
    if not MT.TIER_RE.match(name):
        raise PrefError(f"档位名不合规:{name!r}(形如 codex.default)")
    if model is None and effort is None:
        raise PrefError("至少给模型或思考档")
    engine, purpose = name.split(".", 1)
    expect = None
    if engine in ENGINES:
        cur = expect = tiers.table().get(name)       # tier / model carry over from it: don't write if someone changed it while the list was refreshing
        target = (model or (cur.model if cur else "")).strip()
        if not target:
            raise PrefError(f"{name} 还没有模型,要给一个")
        keep = effort
        if model is None:
            keep = effort or None
        effort = cat.check(engine, purpose, target, keep, cur.effort if cur else "")
        model = target
    return tiers.set_tier(name, model=model, effort=effort, actor=actor, expect=expect, notify=notify)
