# -*- coding: utf-8 -*-
"""Gideon's own model tier table: tier -> backend + model + effort. Design doc: docs/design/agents.md ("Model tier table").

- Source of truth: `gideon.model_tier` in the gideon DB on the NAS (separate from dev-harness's table); **every** tier resolution reads the DB, so edits apply on the next call with no restart.
- One fallback only: the local snapshot `<state dir>/agents/models-cache.json` (written on every successful DB read, with read time); DB unreachable -> use the snapshot + stderr warning.
  No snapshot either -> no cloud tier at all (`get` reports why, that tier is unavailable), ⛔ substituting repo seeds or silently falling back to codex's global default;
  the local qwen tiers are still given (their model name is empty anyway).
- The in-repo `config/models.toml` only initialises: a tier found missing from the DB on read is written into it (existing ones ⛔ touched); later seed edits have no effect.
  With `store=file` (tests / no DB configured) seeds are used directly, without warnings.
- Writes: `set_tier` = DB write + read-back + audit row (model_tier_log) + one push to the owner (notify.owner_push).
"""
from __future__ import annotations

import json
import re
import sys
import time
import uuid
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


class ModelTierUnknown(ModelTierError):
    """Commit result unknown (not visible on read-back after timeout / disconnect): the transaction may still land, ⛔ treat as "not written"."""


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


def _local_only(base: dict[str, Tier]) -> dict[str, Tier]:
    """The only tiers available without DB / snapshot are local ones (model name empty = gateway default, no second set of values)."""
    return {n: Tier(n, t.backend) for n, t in base.items() if t.backend == "qwen"}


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
        self.source = ""                         # db / cache / seed (store=file only) / none (DB unreadable and no snapshot)
        self.in_db: set[str] = set()             # tiers actually present in the DB at the last table()
        self.seeded: list[str] = []              # tiers this object initialised from seeds
        self._warn = warn or (lambda m: print(f"⚠ model tier table: {m}", file=sys.stderr))

    def _conn(self):
        if self._pg is not None:
            return self._pg, self.schema, self.host
        return _db(self.root)

    def table(self) -> dict[str, Tier]:
        """All current tiers. On a successful DB read, tiers missing from the DB are first initialised from seeds."""
        base = seed(self.root)
        from ..dev import backlogdb as BD
        try:
            conn = self._conn()
        except BD.DbError as e:
            return self._fallback(base, f"DB config unavailable ({e})")
        if conn is None:
            self.source, self.note = "seed", ""
            return base
        pg, schema, host = conn
        try:
            got = self._read(pg, schema)
        except (BD.DbError, ValueError) as e:
            return self._fallback(base, f"NAS DB unreadable ({str(e).splitlines()[0][:120] if str(e) else type(e).__name__})")
        missing = [t for n, t in base.items() if n not in got]
        if missing:
            got = self._init_rows(pg, schema, host, missing, got)
        try:
            write_private(_cache_path(), json.dumps({"fetched_at": int(time.time()), "tiers": {k: t.as_dict() for k, t in got.items()}},
                                                    ensure_ascii=False))
        except OSError:
            pass
        self.source, self.note, self.in_db = "db", "", set(got)
        # a tier whose initialisation failed simply doesn't exist (⛔ passing a seed off as the DB value); local qwen has an empty model name anyway, so give it
        return {**_local_only(base), **got}

    def _read(self, pg, schema: str) -> dict[str, Tier]:
        raw = pg.run(f"SELECT coalesce(jsonb_object_agg(tier, jsonb_build_object('backend', backend, 'model', model, "
                     f"'effort', effort)), '{{}}'::jsonb) FROM {schema}.model_tier;")
        return _from_rows(json.loads(raw or "{}"))

    def _init_rows(self, pg, schema: str, host: str, missing: list[Tier], got: dict[str, Tier]) -> dict[str, Tier]:
        """Write tiers missing from the DB (`ON CONFLICT DO NOTHING`: if someone else wrote first, the DB wins) → read back. A failed write only warns, ⛔ failing the read."""
        from ..dev import backlogdb as BD
        q = BD.lit
        by = f"seed@{host}" if host else "seed"
        values = ", ".join(f"({q(t.name)}, {q(t.backend)}, {q(t.model)}, {q(t.effort)}, {q(by)})" for t in missing)
        try:
            pg.run(f"INSERT INTO {schema}.model_tier (tier, backend, model, effort, changed_by) VALUES {values} "
                   f"ON CONFLICT (tier) DO NOTHING;")
            after = self._read(pg, schema)
        except (BD.DbError, ValueError) as e:
            self._warn(f"DB lacks {', '.join(t.name for t in missing)}, initialisation not written ({type(e).__name__}); those tiers are unavailable this time")
            return got
        self.seeded += [t.name for t in missing if t.name in after]
        return after

    def _fallback(self, base: dict[str, Tier], why: str) -> dict[str, Tier]:
        try:
            c = json.loads(_cache_path().read_text(encoding="utf-8"))
            cached = _from_rows(c["tiers"])
            read_at = time.strftime("%F %T", time.localtime(c.get("fetched_at", 0)))
            self.source, self.note = "cache", f"{why}; using local snapshot (read at {read_at})"
            self._warn(self.note)
            return {**_local_only(base), **cached}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.source, self.note = "none", f"{why}; no local snapshot either, cloud tiers unavailable"
            self._warn(self.note)
            return _local_only(base)

    def get(self, name: str) -> Tier:
        t = self.table().get(name)
        if t is None and self.source == "none":
            raise ModelTierError(f"cannot read tier {name}: {self.note}")
        if t is None:
            raise ModelTierError(f"no such tier: {name} (known: {', '.join(sorted(seed(self.root)))})")
        return t

    # ---- writes
    def _current(self, pg, schema: str, name: str) -> tuple[str, dict[str, Tier]]:
        """Read the DB right before writing → (JSON of this row's stored value, empty string if none; full table). Unreadable DB raises (⛔ treat snapshot / seed as current)."""
        from ..dev import backlogdb as BD
        tbl = self.table()                         # full table first: missing tiers get initialised here, so the raw value read below is meaningful
        if self.source != "db":
            raise ModelTierError("cannot read the current DB value, ⛔ no blind edit")
        try:
            raw = pg.run(f"SELECT jsonb_build_object('model', model, 'effort', effort) FROM {schema}.model_tier "
                         f"WHERE tier = {BD.lit(name)};").strip()
        except BD.DbError as e:
            raise ModelTierError(f"cannot read the current DB value, ⛔ no blind edit ({str(e).splitlines()[0][:100] if str(e) else type(e).__name__})") from None
        if not raw:
            tbl.pop(name, None)                    # row removed after the full read: ⛔ keep editing from the removed value
        if raw:      # "current value" is taken from the raw value the guard checks: a change-and-revert between the reads can't skew the audit's old value
            tbl[name] = _from_rows({name: {**json.loads(raw), "backend": name.split(".")[0]}})[name]
        return raw, tbl

    def set_tier(self, name: str, *, model: str | None = None, effort: str | None = None, actor: str = "", undo_of: int = 0,
                 expect: Tier | None = None, notify=None) -> tuple[Tier | None, Tier]:
        """-> (old, new). DB write -> read back and compare -> audit -> notify owner. DB unreachable raises (never writes locally). `actor` is the audit "who";
        `undo_of` = which audit row is being undone (recorded even if the value is unchanged, so repeated undo moves on).
        Whether the model name is in the list is checked by `modelcatalog.set_model` (CLI / panel both use it)."""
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
        raw, tbl = self._current(pg, schema, name)
        cur = tbl.get(name)
        existed = bool(raw)
        if expect is not None and cur != expect:
            raise ModelTierError(f"{name} was just changed by someone else (now {cur.model if cur else '(empty)'}), not written; check before editing")
        new = Tier(name, name.split(".")[0], cur.model if model is None and cur else (model or ""),
                   cur.effort if effort is None and cur else (effort or ""))
        if new == cur and existed and not undo_of:
            return cur, new
        q = BD.lit
        token = uuid.uuid4().hex
        by = f"{actor}@{host}" if actor else host
        doc = {**new.as_dict(), **({"undo_of": undo_of} if undo_of else {}), "w": token}
        commit_change(pg, schema, [
            *([undo_guard(schema, undo_of)] if undo_of else []),
            tier_guard(schema, name, raw),
            f"INSERT INTO {schema}.model_tier (tier, backend, model, effort, changed_by) VALUES "
            f"({q(name)}, {q(new.backend)}, {q(new.model)}, {q(new.effort)}, {q(by)}) "
            f"ON CONFLICT (tier) DO UPDATE SET backend = EXCLUDED.backend, model = EXCLUDED.model, effort = EXCLUDED.effort, "
            f"rev = {schema}.model_tier.rev + 1, changed_by = EXCLUDED.changed_by, changed_at = now();",
            f"INSERT INTO {schema}.model_tier_log (tier, old, new, changed_by) VALUES "
            f"({q(name)}, {q(json.dumps(cur.as_dict())) + '::jsonb' if cur and existed else 'NULL'}, "
            f"{q(json.dumps(doc, ensure_ascii=False))}::jsonb, {q(by)});"], token)
        self.table()                               # refresh the local cache: if the DB drops right after, ⛔ fall back to the pre-change value
        (notify or _notify)(name, cur if existed else None, new, by)
        return (cur if existed else None), new

    def unset_tier(self, name: str, *, actor: str = "", undo_of: int = 0, notify=None) -> tuple[Tier | None, Tier]:
        """Undo a "first-time set": write the tier back to its initial value (delete the row if there is no seed), in one transaction with the audit → (old, new)."""
        from ..dev import backlogdb as BD
        conn = self._conn()
        if conn is None:
            raise ModelTierError("no DB configured (store=file): change tiers on a host that can reach the NAS")
        pg, schema, host = conn
        pg.timeout = max(pg.timeout, 20)
        raw, tbl = self._current(pg, schema, name)
        cur = tbl.get(name)
        init = seed(self.root).get(name)
        new = init or Tier(name, name.split(".")[0])
        if not raw:
            if undo_of:                            # the row to undo is gone = someone else undid first, ⛔ report success
                raise ModelTierError("this item was just changed by someone else, not written; check `models log` first")
            return cur, new
        q = BD.lit
        token = uuid.uuid4().hex
        by = f"{actor}@{host}" if actor else host
        doc = {**new.as_dict(), **({"undo_of": undo_of} if undo_of else {}), "w": token}
        write = (f"UPDATE {schema}.model_tier SET model = {q(new.model)}, effort = {q(new.effort)}, rev = rev + 1, "
                 f"changed_by = {q(by)}, changed_at = now() WHERE tier = {q(name)};") if init else \
            f"DELETE FROM {schema}.model_tier WHERE tier = {q(name)};"
        commit_change(pg, schema, [
            *([undo_guard(schema, undo_of)] if undo_of else []),
            tier_guard(schema, name, raw),
            write,
            f"INSERT INTO {schema}.model_tier_log (tier, old, new, changed_by) VALUES "
            f"({q(name)}, {q(json.dumps(cur.as_dict()))}::jsonb, {q(json.dumps(doc))}::jsonb, {q(by)});"], token)
        self.table()
        (notify or _notify)(name, cur, new, by)
        return cur, new


#: a settings-change transaction takes this lock first: preconditions (old value, undo target) are checked under it, so concurrent edits can't misrecord / overwrite
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('gideon.model_settings'));"


def guard_sql(cond: str) -> str:
    """Precondition under the lock: if `cond` (boolean SQL) is false, fail the whole transaction (divide by zero)."""
    return f"SELECT 1 / (CASE WHEN {cond} THEN 1 ELSE 0 END);"


def tier_guard(schema: str, name: str, raw: str) -> str:
    """The stored value of this tier is still the one just read (empty string = no row yet)."""
    from ..dev import backlogdb as BD
    want = BD.lit(raw) + "::jsonb" if raw else "NULL::jsonb"
    return guard_sql(f"(SELECT jsonb_build_object('model', model, 'effort', effort) FROM {schema}.model_tier "
                     f"WHERE tier = {BD.lit(name)}) IS NOT DISTINCT FROM {want}")


def latest_change_sql(schema: str, columns: str = "l.id") -> str:
    """The latest audited change not yet undone and not itself an undo (the undo target)."""
    return (f"SELECT {columns} FROM {schema}.model_tier_log l WHERE l.new->>'undo_of' IS NULL AND NOT EXISTS "
            f"(SELECT 1 FROM {schema}.model_tier_log u WHERE u.new->>'undo_of' = l.id::text) ORDER BY l.id DESC LIMIT 1")


def undo_guard(schema: str, undo_of: int) -> str:
    return guard_sql(f"({latest_change_sql(schema)}) IS NOT DISTINCT FROM {int(undo_of)}")


def commit_change(pg, schema: str, statements: list[str], token: str) -> dict:
    """Run one change under the lock (guards + audit row + value write, one transaction) → read back the audit row {old} by this token; raise ModelTierError if not committed."""
    from ..dev import backlogdb as BD
    why, unsure = "", False
    try:
        pg.run("\n".join(["BEGIN;", LOCK_SQL, *statements, "COMMIT;"]))
    except BD.UnknownOutcome:
        unsure = True                              # outcome unknown: read back below, counts only if visible, ⛔ rewrite
    except BD.DbError as e:
        why = str(e)
    raw = pg.run(f"SELECT to_jsonb(r) FROM (SELECT old FROM {schema}.model_tier_log WHERE new->>'w' = {BD.lit(token)}) r;")
    if raw.strip():
        return json.loads(raw)
    if "division by zero" in why:
        raise ModelTierError("this item was just changed by someone else, not written; check `models log` first")
    first = why.strip().splitlines()[0][:120] if why.strip() else ""
    raise (ModelTierUnknown if unsure else ModelTierError)(f"no record of the write on read-back{(': ' + first) if first else ''}; ⛔ do not treat as success, check `models panel` first")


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
