# -*- coding: utf-8 -*-
"""Gideon's own model tier table: tier -> backend + model + effort. Design doc: docs/design/agents.md ("Model tier table").

- Source of truth: `gideon.model_tier` in the gideon DB on the NAS (separate from dev-harness's table); **every** tier resolution reads the DB, so edits apply on the next call with no restart.
- Local cache `<state dir>/agents/models-cache.json`: refreshed on every read; DB unreachable -> use the cache + stderr warning (never silently fall back to codex's global default).
  No cache either -> use the in-repo `config/models.toml` seed values and warn.
- The in-repo config only holds the schema and first-run seeds; with `store=file` (tests / no DB configured) only seeds are used, without warnings.
- Writes: `set_tier` = DB write + read-back + audit row (model_tier_log) + one push to the owner (notify.owner_push).
"""
from __future__ import annotations

import json
import re
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .base import agents_dir, write_private

SEED_FILE = Path("config") / "models.toml"
TIER_RE = re.compile(r"^(codex|claude|qwen|agy)\.[a-z0-9_]+$")
READ_TIMEOUT_S = 8
#: Every cloud reasoning tier is permanently capped at high (no xhigh/max; astra is never used).
CLOUD_EFFORT_CEILING = "high"
ABOVE_CLOUD_CEILING = frozenset({"xhigh", "max"})
FORBIDDEN_MODELS = ("astra",)
#: Effort levels each backend accepts (cloud capped at high; local qwen thinking is set by the caller and takes no effort).
EFFORTS = {"codex": ("none", "minimal", "low", "medium", "high"),
           "claude": ("low", "medium", "high"),
           "qwen": (),
           "agy": ("low", "medium", "high")}     # the model name itself often carries the level (gemini-4-neon-high)


def cap_cloud_effort(effort: str, backend: str = "") -> str:
    """Cap cloud effort at high (xhigh / max -> high); local qwen is exempt. Pure function."""
    e = str(effort or "").strip().lower()
    if not e or backend == "qwen":
        return str(effort or "").strip()
    return CLOUD_EFFORT_CEILING if e in ABOVE_CLOUD_CEILING else e


def cap_cloud_model_suffix(model: str, backend: str = "") -> str:
    """Clamp a cloud model name with an effort suffix (e.g. gemini-4-neon-xhigh / -max) to -high. Pure function."""
    m = str(model or "").strip()
    if not m or backend == "qwen":
        return m
    low = m.lower()
    for suf in ("-xhigh", "-max"):
        if low.endswith(suf):
            return m[:-len(suf)] + "-" + CLOUD_EFFORT_CEILING
    return m


def check_cloud_model_allowed(model: str) -> str:
    """Banned cloud model check (astra is never used) -> empty string = allowed, otherwise the reason. Pure function."""
    low = str(model or "").strip().lower()
    for bad in FORBIDDEN_MODELS:
        if bad in low:
            return f"cloud model {model!r} hits banned term {bad!r} (codex max is gpt-6.2-sol high; never astra)"
    return ""


class ModelTierError(RuntimeError):
    pass


@dataclass(frozen=True)
class Tier:
    name: str
    backend: str
    model: str = ""
    effort: str = ""

    def as_dict(self) -> dict:
        return {"backend": self.backend, "model": self.model, "effort": self.effort}


def seed(root: Path | None = None) -> dict[str, Tier]:
    from ..config import REPO_ROOT
    d = tomllib.loads(((root or REPO_ROOT) / SEED_FILE).read_text(encoding="utf-8"))
    out: dict[str, Tier] = {}
    for k, v in d.get("tier", {}).items():
        b = v["backend"]
        out[k] = Tier(k, b, cap_cloud_model_suffix(v.get("model", ""), b), cap_cloud_effort(v.get("effort", ""), b))
    return out


def _cache_path() -> Path:
    return agents_dir() / "models-cache.json"


def _from_rows(rows: dict) -> dict[str, Tier]:
    out: dict[str, Tier] = {}
    for k, v in rows.items():
        if TIER_RE.match(k) and isinstance(v, dict):
            b = v.get("backend", k.split(".")[0])
            out[k] = Tier(k, b, cap_cloud_model_suffix(v.get("model", ""), b), cap_cloud_effort(v.get("effort", ""), b))
    return out


def _db(root: Path | None = None):
    """-> (Pg, schema, host) or None (store=file / no DB configured)."""
    from ..config import REPO_ROOT
    from ..dev import backlogdb as BD
    from ..hostid import host_id
    conf = BD.load_conf(root or REPO_ROOT)
    if conf is None:
        return None
    host = host_id()
    pg = BD.pg_for(conf, host, appname="gideon-models")
    pg.timeout = min(pg.timeout, READ_TIMEOUT_S)
    return pg, conf.schema, host


class ModelTiers:
    def __init__(self, root: Path | None = None, *, pg=None, schema: str = "gideon", host: str = "", warn=None):
        self.root = root
        self._pg, self.schema, self.host = pg, schema, host
        self.note = ""
        self.source = ""                         # db / cache / seed
        self.in_db: set[str] = set()             # tiers actually present in the DB at the last table()
        self._warn = warn or (lambda m: print(f"⚠ model tier table: {m}", file=sys.stderr))

    def _conn(self):
        if self._pg is not None:
            return self._pg, self.schema, self.host
        return _db(self.root)

    def table(self) -> dict[str, Tier]:
        """All current tiers (tiers missing from the DB are filled from seeds)."""
        base = seed(self.root)
        from ..dev import backlogdb as BD
        try:
            conn = self._conn()
        except BD.DbError as e:
            return self._fallback(base, f"DB config unavailable ({e})")
        if conn is None:
            self.source, self.note = "seed", ""
            return base
        pg, schema, _ = conn
        try:
            raw = pg.run(f"SELECT coalesce(jsonb_object_agg(tier, jsonb_build_object('backend', backend, 'model', model, "
                         f"'effort', effort)), '{{}}'::jsonb) FROM {schema}.model_tier;")
            rows = json.loads(raw or "{}")
        except (BD.DbError, ValueError) as e:
            return self._fallback(base, f"NAS DB unreadable ({str(e).splitlines()[0][:120] if str(e) else type(e).__name__})")
        got = _from_rows(rows)
        try:
            write_private(_cache_path(), json.dumps({"fetched_at": int(time.time()), "tiers": {k: t.as_dict() for k, t in got.items()}},
                                                    ensure_ascii=False))
        except OSError:
            pass
        self.source, self.note, self.in_db = "db", "", set(got)
        return {**base, **got}

    def _fallback(self, base: dict[str, Tier], why: str) -> dict[str, Tier]:
        try:
            c = json.loads(_cache_path().read_text(encoding="utf-8"))
            cached = _from_rows(c["tiers"])
            self.source, self.note = "cache", f"{why}; using local cache (read at {time.strftime('%F %T', time.localtime(c.get('fetched_at', 0)))})"
            self._warn(self.note)
            return {**base, **cached}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.source, self.note = "seed", f"{why}; no local cache either, using in-repo seeds"
            self._warn(self.note)
            return base

    def get(self, name: str) -> Tier:
        t = self.table().get(name)
        if t is None:
            raise ModelTierError(f"no such tier: {name} (known: {', '.join(sorted(seed(self.root)))})")
        return t

    # ---- writes
    def set_tier(self, name: str, *, model: str | None = None, effort: str | None = None, notify=None) -> tuple[Tier | None, Tier]:
        """-> (old, new). DB write -> read back and compare -> audit -> notify owner. DB unreachable raises (never writes locally)."""
        from ..dev import backlogdb as BD
        if not TIER_RE.match(name):
            raise ModelTierError(f"invalid tier name: {name!r} (expected e.g. codex.default)")
        if model is None and effort is None:
            raise ModelTierError("give at least --model or --effort")
        backend = name.split(".")[0]
        if backend != "qwen":
            if model:
                why_bad = check_cloud_model_allowed(model)
                if why_bad:
                    raise ModelTierError(why_bad)
                if model.strip().lower().endswith(("-xhigh", "-max")):
                    raise ModelTierError(f"cloud model {model!r} is above the cloud effort cap: cloud tiers are permanently capped at {CLOUD_EFFORT_CEILING} (no xhigh/max)")
            if effort and effort.strip().lower() in ABOVE_CLOUD_CEILING:
                raise ModelTierError(f"cloud reasoning tiers are permanently capped at {CLOUD_EFFORT_CEILING}; {effort!r} not allowed")
        if effort and effort not in EFFORTS[backend]:
            raise ModelTierError(f"{backend} does not accept effort {effort!r} (allowed: {', '.join(EFFORTS[backend]) or 'none, leave empty'})")
        conn = self._conn()
        if conn is None:
            raise ModelTierError("no DB configured (store=file): change tiers on a host that can reach the NAS")
        pg, schema, host = conn
        pg.timeout = max(pg.timeout, 20)
        tbl = self.table()
        cur = tbl.get(name)
        existed = name in self.in_db
        new = Tier(name, name.split(".")[0], cur.model if model is None and cur else (model or ""),
                   cur.effort if effort is None and cur else (effort or ""))
        if new == cur and existed:
            return cur, new
        q = BD.lit
        j = q(json.dumps(new.as_dict(), ensure_ascii=False))
        try:
            pg.run(
                f"BEGIN;\n"
                f"INSERT INTO {schema}.model_tier (tier, backend, model, effort, changed_by) VALUES "
                f"({q(name)}, {q(new.backend)}, {q(new.model)}, {q(new.effort)}, {q(host)}) "
                f"ON CONFLICT (tier) DO UPDATE SET backend = EXCLUDED.backend, model = EXCLUDED.model, effort = EXCLUDED.effort, "
                f"rev = {schema}.model_tier.rev + 1, changed_by = EXCLUDED.changed_by, changed_at = now();\n"
                f"INSERT INTO {schema}.model_tier_log (tier, old, new, changed_by) VALUES "
                f"({q(name)}, {q(json.dumps(cur.as_dict())) + '::jsonb' if cur and existed else 'NULL'}, {j}::jsonb, {q(host)});\n"
                f"COMMIT;")
        except BD.UnknownOutcome:
            pass                                   # outcome unknown: the read-back below decides
        back = ModelTiers(self.root, pg=pg, schema=schema, host=host, warn=lambda m: None)
        got = back.table().get(name)
        if back.source != "db" or got != new:
            raise ModelTierError(f"read-back mismatch after write (DB has {got}, expected {new}); outcome unknown, do NOT treat as success, check `models show` first")
        (notify or _notify)(name, cur if existed else None, new, host)
        return (cur if existed else None), new


def _notify(name: str, old: Tier | None, new: Tier, host: str) -> None:
    from .. import notifyclient
    # Owner notification (Feishu push, Chinese by design).
    was = f"{old.model or '(空)'}/{old.effort or '-'}" if old else "(新档位)"
    notifyclient.push(f"模型档位改了:{name}", f"{host} 把 {name} 从 {was} 改成 {new.model or '(空)'}/{new.effort or '-'}",
                      "dev.session")


_default: ModelTiers | None = None


def tiers() -> ModelTiers:
    """Process-wide instance (caches only the object; every get still reads the DB)."""
    global _default
    if _default is None:
        _default = ModelTiers()
    return _default


def resolve(backend: str, purpose: str = "default") -> Tier:
    """For runner: codex / claude / qwen / agy + default / review -> tier."""
    return tiers().get(f"{backend}.{purpose or 'default'}")
