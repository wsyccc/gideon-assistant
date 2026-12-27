# -*- coding: utf-8 -*-
"""Online settings for cloud model choice: per-level engine order + change trail / undo. Design doc docs/design/model-panel.md.

- **Level** = one row Alex sees: Chinese name + engine order + which model each provider in it uses (`<engine>.<tier>`, source of truth still
  `modeltiers`' gideon.model_tier). Features using the same level change together; the feature list comes from `config/agent_uses.toml` (`modelpanel`).
- Order source of truth = NAS `gideon.model_order` (only levels Alex changed; no row / engines NULL = follow the repo default). Read on **every** call →
  takes effect on the next call; DB unreadable → local cache → repo default, logged (⛔ never raised to the caller).
- The default order ⛔ is not copied: computed from `runner`'s chains and `engine_prefs.toml` (incl. the Claude priority window); a changed order applies as is, no window reshuffling.
- Audit: same `model_tier_log` as tier changes (order rows `tier = 'order:<level>'`); undo = restore the latest not-yet-undone change, repeated presses go further back.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass

from . import enginepref as EP
from . import modeltiers as MT
from .base import agents_dir, write_private

LOG = logging.getLogger(__name__)
ORDER_PREFIX = "order:"
ENGINE_LABELS = {"qwen": "本地 Qwen", "codex": "Codex", "agy": "agy", "claude": "Claude", "openai_api": "OpenAI 直调(送的额度)"}


class Chain(tuple):
    """Engine chain. `level` = which level it belongs to (an online-changed order is used if present); `fixed` = already a changed order, ⛔ no window reshuffling.
    Slices keep fixed and drop level (a slice is "from this entry on", ⛔ don't apply the whole level order again).
    `origin` = which level this is the **whole** chain of: survives `effective` (`level` doesn't); single tiers and slices lack it (gift credit is prepended only to whole chains)."""

    def __new__(cls, items=(), level: str = "", fixed: bool = False, origin: str = ""):
        self = super().__new__(cls, items)
        self.level, self.fixed, self.origin = level, fixed, origin or level
        return self

    def __getitem__(self, i):
        got = super().__getitem__(i)
        return Chain(got, fixed=self.fixed) if isinstance(i, slice) else got

    def __getnewargs__(self):
        return (tuple(self), self.level, self.fixed, self.origin)


@dataclass(frozen=True)
class Level:
    id: str
    label: str
    tier: str                     # which models: <engine>.<tier>
    engines: tuple[str, ...]      # engines this level may choose (those in the default order; removed ones can be added back)
    editable: bool = True
    note: str = ""


LEVELS: dict[str, Level] = {x.id: x for x in (
    # Chinese by design: level labels, notes and PrefError messages are shown to Alex on the panel.
    Level("default", "日常", "default", ("qwen", "codex", "agy", "claude")),
    Level("cloud", "云端接手(本地接不住时)", "default", ("codex", "agy", "claude"), editable=False,
          note="跟「日常」走,去掉本地那一家"),
    Level("review", "审稿与深度分析", "review", ("codex", "agy", "claude")),
    Level("code_review", "代码审查", "review", ("codex", "claude", "agy"), note="模型与「审稿与深度分析」共用"),
    Level("dev", "写代码", "dev", ("claude", "agy", "codex")),
    Level("ops", "只读排查", "dev", ("claude", "agy"), note="模型与「写代码」共用"),
    Level("doctor", "纠错", "doctor", ("codex", "agy", "claude")),
)}


#: some of these levels have work agy can't take (mail classification without network, very long diffs)
NEEDS_FULL_CLOUD = ("default", "code_review")


class PrefError(ValueError):
    """Setting invalid / cannot be written (message shown to Alex directly)."""


class PrefUnknown(PrefError):
    """Commit outcome unknown: it may still reach the DB later, the API ⛔ must not report "not written"."""


def check_order(level: str, engines) -> tuple[str, ...]:
    """Pre-write criteria → normalized order; PrefError if invalid. ⛔ Never leave a level with no model at all."""
    lv = LEVELS.get(level)
    if lv is None:
        raise PrefError(f"没有这一档:{level}(有:{'、'.join(f'{x.id}={x.label}' for x in LEVELS.values() if x.editable)})")
    if not lv.editable:
        raise PrefError(f"「{lv.label}」不单独设:{lv.note}")
    names = tuple(str(x).strip() for x in engines if str(x).strip())
    if not names:
        raise PrefError(f"「{lv.label}」至少要留一个模型,⛔ 改到一个都不剩")
    bad = [x for x in names if x not in lv.engines]
    if bad:
        raise PrefError(f"「{lv.label}」不能用 {'、'.join(bad)}(可选:{'、'.join(lv.engines)})")
    if len(set(names)) != len(names):
        raise PrefError(f"顺序里有重复:{'、'.join(names)}")
    if level in NEEDS_FULL_CLOUD and not set(names) & {"codex", "claude"}:
        raise PrefError(f"「{lv.label}」至少要留 Codex 或 Claude:本地接不住时要有人接手,agy 做不了不许联网的活和超长内容")
    return names


def default_order(level: str, now: float | None = None) -> tuple[str, ...]:
    """Repo default order (incl. the Claude priority window). Chains are defined only in runner / engine_prefs, computed here."""
    from . import runner as R
    if level == "code_review":
        return EP.review_chain()
    if level in ("dev", "ops"):
        return EP.dev_order(ops=level == "ops", now=now)
    base = {"default": R.CHAIN, "cloud": R.CLOUD_CHAIN, "review": R.REVIEW_CHAIN, "doctor": R.DOCTOR_CHAIN}[level]
    return EP.claude_before_agy(tuple(base), now)


def pick(level: str, overrides: dict) -> tuple[str, ...] | None:
    """Does this level have a changed order (cloud follows default). Pure function."""
    if level == "cloud":
        got = overrides.get("default")
        return tuple(x for x in got if x != "qwen") if got else None
    return overrides.get(level)


def _clean(rows) -> dict[str, tuple[str, ...]]:
    """DB / cache rows → accept only valid ones (a hand-broken row counts as unchanged, ⛔ callers must not get an empty order)."""
    out: dict[str, tuple[str, ...]] = {}
    for level, engines in (rows or {}).items():
        if not isinstance(engines, (list, tuple)):
            continue
        try:
            out[level] = check_order(level, engines)
        except PrefError as e:
            LOG.warning("level %s in the model order settings is invalid, using the default: %s", level, e)
    return out


def _cache_path():
    return agents_dir() / "model-orders-cache.json"


class ModelPrefs:
    """Read / write of order settings. Same DB connection as `ModelTiers` (`pg` injected for tests)."""

    def __init__(self, root=None, *, pg=None, schema: str = "gideon", host: str = "", warn=None):
        self.root = root
        self.tiers = MT.ModelTiers(root, pg=pg, schema=schema, host=host, warn=warn)
        self.source = ""                                   # db / cache / default
        self._warn = warn or (lambda m: LOG.warning("model order settings: %s", m))

    def require_db(self):
        """Write path / audit: the DB must be reachable (⛔ never write locally instead). → (pg, schema, host)"""
        conn = self.tiers._conn()
        if conn is None:
            raise PrefError("没有配库(store=file):改设置要在能连群晖的机器上做")
        conn[0].timeout = max(conn[0].timeout, 20)
        return conn

    def orders(self) -> dict[str, tuple[str, ...]]:
        """Orders Alex changed {level: engines}. DB unreadable → cache → empty (follow default), logged, ⛔ never raise."""
        from ..dev import backlogdb as BD
        try:
            conn = self.tiers._conn()
            if conn is None:
                self.source = "default"
                return {}
            pg, schema, _ = conn
            raw = pg.run(f"SELECT coalesce(jsonb_object_agg(level, engines), '{{}}'::jsonb) FROM {schema}.model_order "
                         f"WHERE engines IS NOT NULL;")
            rows = json.loads(raw or "{}")
        except (BD.DbError, ValueError, OSError) as e:
            return self._fallback(str(e).splitlines()[0][:120] if str(e) else type(e).__name__)
        got = _clean(rows)
        try:
            write_private(_cache_path(), json.dumps({"fetched_at": int(time.time()), "orders": got}))
        except OSError:
            pass
        self.source = "db"
        return got

    def _fallback(self, why: str) -> dict[str, tuple[str, ...]]:
        try:
            got = _clean(json.loads(_cache_path().read_text(encoding="utf-8"))["orders"])
            self.source = "cache"
            self._warn(f"NAS unreadable ({why}), using the local cache")
            return got
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.source = "default"
            self._warn(f"NAS unreadable ({why}) and no local cache, using the repo default")
            return {}

    # ---- writes
    def set_order(self, level: str, engines, *, actor: str = "", undo_of: int = 0, notify=None) -> tuple:
        """Change a level's order (engines=None = restore default) → (old, new); None = default. Write → audit → read back."""
        from ..dev import backlogdb as BD
        if level not in LEVELS or not LEVELS[level].editable:
            check_order(level, ())                                    # raises with the reason spelled out
        new = None if engines is None else check_order(level, engines)
        pg, schema, host = self.require_db()
        old = self.orders().get(level)
        if self.source != "db":
            raise PrefError("读不到库里现在的值,⛔ 不盲改")
        if old == new and not undo_of:
            return old, new
        q = BD.lit
        token = uuid.uuid4().hex
        by = f"{actor}@{host}" if actor else host
        new_doc = {**({"engines": list(new)} if new else {"default": True}), **({"undo_of": undo_of} if undo_of else {}), "w": token}
        engines_sql = q(json.dumps(list(new))) + "::jsonb" if new else "NULL"
        try:
            row = MT.commit_change(pg, schema, [
                # undo checks its target; a normal change checks "really changing" (two requests setting the same value ⛔ must not log twice, undo would hit a no-op)
                MT.undo_guard(schema, undo_of) if undo_of else MT.guard_sql(
                    f"(SELECT engines FROM {schema}.model_order WHERE level = {q(level)}) IS DISTINCT FROM {engines_sql}"),
                # audit first (old value read inside the same transaction and lock), then write the value
                f"INSERT INTO {schema}.model_tier_log (tier, old, new, changed_by) VALUES ({q(ORDER_PREFIX + level)}, "
                f"(SELECT jsonb_build_object('engines', engines) FROM {schema}.model_order WHERE level = {q(level)} "
                f"AND engines IS NOT NULL), {q(json.dumps(new_doc))}::jsonb, {q(by)});",
                f"INSERT INTO {schema}.model_order (level, engines, changed_by) VALUES ({q(level)}, {engines_sql}, {q(by)}) "
                f"ON CONFLICT (level) DO UPDATE SET engines = EXCLUDED.engines, rev = {schema}.model_order.rev + 1, "
                f"changed_by = EXCLUDED.changed_by, changed_at = now();"], token)
        except MT.ModelTierUnknown as e:
            raise PrefUnknown(str(e)) from None
        except MT.ModelTierError as e:
            raise PrefError(str(e)) from None
        was = (row.get("old") or {}).get("engines")
        old = tuple(was) if was else None
        self.orders()                              # refresh the local cache
        (notify or _notify_order)(level, old, new, by)
        return old, new

    def history(self, limit: int = 20) -> list[dict]:
        """Recent changes (order and model share one table), newest first: who / when / from what to what."""
        pg, schema, _ = self.require_db()
        raw = pg.run(f"SELECT coalesce(jsonb_agg(r ORDER BY r.id DESC), '[]'::jsonb) FROM (SELECT id, tier AS key, old, new - 'w' AS new, "
                     f"changed_by AS by, to_char(changed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS at "
                     f"FROM {schema}.model_tier_log ORDER BY id DESC LIMIT {int(limit)}) r;")
        return json.loads(raw or "[]")

    def last_change(self) -> dict | None:
        """Latest change not yet undone and not itself an undo."""
        pg, schema, _ = self.require_db()
        raw = pg.run(f"SELECT to_jsonb(r) FROM ({MT.latest_change_sql(schema, 'l.id, l.tier AS key, l.old, l.new')}) r;")
        return json.loads(raw) if raw.strip() else None

    def undo(self, *, actor: str = "", expect_id: int = 0, notify=None, notify_tier=None) -> dict:
        """Undo the last change → {key, old, new} (old = before the undo, new = after).
        `expect_id` = the change id the caller saw: mismatch → don't undo (the same undo request arriving twice ⛔ must not step back twice)."""
        row = self.last_change()
        if row is None:
            raise PrefError("没有可撤回的改动")
        if expect_id and int(row["id"]) != expect_id:
            raise PrefError("最近一次改动已经不是你看到的那条(撤过了,或别人又改了),这次没撤;刷新后再看")
        key, was = str(row["key"]), row.get("old")
        if key.startswith(ORDER_PREFIX):
            old, new = self.set_order(key[len(ORDER_PREFIX):], (was or {}).get("engines"), actor=actor,
                                      undo_of=int(row["id"]), notify=notify)
            return {"key": key, "old": list(old) if old else None, "new": list(new) if new else None}
        if was:
            backend = key.split(".")[0]
            old, new = self.tiers.set_tier(key, model=MT.cap_cloud_model_suffix(was.get("model", ""), backend),
                                           effort=MT.cap_cloud_effort(was.get("effort", ""), backend), actor=actor,
                                           undo_of=int(row["id"]), notify=notify_tier)
        else:                                                         # nothing in the DB originally = delete the override, keep following the repo default
            old, new = self.tiers.unset_tier(key, actor=actor, undo_of=int(row["id"]), notify=notify_tier)
        return {"key": key, "old": old.as_dict() if old else None, "new": new.as_dict()}


def _notify_order(level: str, old, new, by: str) -> None:
    from .. import notifyclient

    def show(order):
        return " → ".join(ENGINE_LABELS.get(x, x) for x in order) if order else "默认"
    label = LEVELS[level].label
    notifyclient.push(f"模型顺序改了:{label}", f"{by} 把「{label}」从 {show(old)} 改成 {show(new)}", "dev.session")


def any_usable(engines) -> bool:
    """Is anything in this chain usable (unusable only if the pool explicitly says the whole family has no usable account)."""
    from . import poolclient as PC
    return any(x not in PC.SUBSCRIPTION_FAMILIES or PC.family_usable(x) is not False for x in engines)


def override(level: str) -> Chain | None:
    """This level's changed order (Chain, fixed); unchanged → None. Read each time, ⛔ never raises."""
    try:
        got = pick(level, ModelPrefs().orders())
        if got and not any_usable(got):
            LOG.warning("changed order %s has no usable account now, using the default order this time", "→".join(got))
            return None
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as e:   # an unreadable setting must never fail the model call
        LOG.warning("cannot read model order settings, using the default: %s: %s", type(e).__name__, str(e)[:120])
        return None
    return Chain(got, fixed=True) if got else None


def effective(chain: tuple[str, ...], now: float | None = None) -> Chain:
    """Chain from the call site → the order to use now: a changed level uses its change; else the original chain + Claude priority window."""
    if getattr(chain, "fixed", False):
        return chain
    level = getattr(chain, "level", "")
    origin = getattr(chain, "origin", "")
    if level and (got := override(level)) is not None:
        return Chain(got, fixed=True, origin=origin)
    try:
        return Chain(EP.claude_before_agy(tuple(chain), now), origin=origin)
    except EP.EnginePrefError as e:                    # broken preference file: use the original chain and say so, ⛔ don't make every model call raise
        LOG.warning("cannot read engine preferences, using the original chain (no Claude priority window): %s", e)
        return Chain(tuple(chain), origin=origin)
