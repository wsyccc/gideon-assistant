# -*- coding: utf-8 -*-
"""Expert capability catalog: every expert's full set of officially supported capabilities, not only the ones
Gideon wires up. Table `gideon.catalog_item` (migration `backlog_sql/0004_catalog.sql`) in the same gideon database,
connected the same way as `backlogdb.py` (`[transport]` in `config/backlog.toml`).

One row = one capability / integration / package. Four statuses: `enabled` (already a Gideon capability) /
`configured` (set up in the system but not wired into Gideon) / `available` (supported but not set up) /
`unsupported`. Collectors (`catalog_collect.py`) refresh a whole expert prefix (`CatalogDb.replace`: DELETE the
prefix + re-INSERT in one transaction); `checked_at` is the "last verified" time.

Search (`search`) is not plain tsvector: Chinese queries (「特斯拉电量」 = "Tesla battery level") don't match a catalog of mostly English
product names / categories, so `catalog_aliases.expand` first expands Chinese words into English / category
synonyms, then `ILIKE '%term%'` runs over `search_text` (GENERATED from item/summary/category/requires). The table
is small, so a sequential scan is fine. ⛔ No `pg_trgm`: that contrib extension is not installed on every PG
runtime (see the migration comment). The built-in tsvector index is kept for future word-form ranking.
⛔ This module only stores / searches; no expert collection logic (collectors live in `catalog_collect.py`).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import backlogdb as BD

STATUSES = ("enabled", "configured", "available", "unsupported")
#: Byte budget for search output (Qwen reads it in one go); over budget it truncates from the end and says how many are hidden.
SEARCH_BUDGET_BYTES = 2048


@dataclass(frozen=True)
class CatalogItem:
    id: str                      # "<expert prefix>:<slug>", e.g. "ha:tesla_fleet"
    expert: str                  # "gideon-ha"
    item: str                    # display name, e.g. "Tesla Fleet"
    summary: str = ""
    category: str = ""
    source_url: str = ""
    status: str = "available"
    requires: str = ""
    extra: dict = field(default_factory=dict)


def validate(prefix: str, items: list[CatalogItem]) -> None:
    for it in items:
        if not it.id.startswith(prefix):
            raise ValueError(f"item id {it.id!r} does not belong to prefix {prefix!r}")
        if it.status not in STATUSES:
            raise ValueError(f"item {it.id} has an invalid status: {it.status!r}")


@dataclass
class CatalogDb:
    pg: BD.Pg
    schema: str = "gideon"

    def replace(self, prefix: str, items: list[CatalogItem]) -> int:
        """Replace a whole id prefix (one transaction): a collector re-run re-verifies everything under that prefix."""
        validate(prefix, items)
        rows = ",\n".join(
            f"({BD.lit(it.id)}, {BD.lit(it.expert)}, {BD.lit(it.item)}, {BD.lit(it.summary)}, "
            f"{BD.lit(it.category)}, {BD.lit(it.source_url)}, {BD.lit(it.status)}, {BD.lit(it.requires)}, "
            f"{BD.lit(json.dumps(it.extra, ensure_ascii=False))}::jsonb)"
            for it in items
        )
        insert = (f"INSERT INTO {self.schema}.catalog_item "
                  f"(id, expert, item, summary, category, source_url, status, requires, extra) "
                  f"VALUES\n{rows};") if items else ""
        self.pg.run(f"BEGIN;\nDELETE FROM {self.schema}.catalog_item WHERE id LIKE {BD.lit(prefix + '%')};\n"
                    f"{insert}\nCOMMIT;")
        return len(items)

    def count(self, prefix: str | None = None) -> int:
        where = f" WHERE id LIKE {BD.lit(prefix + '%')}" if prefix else ""
        return int(self.pg.run(f"SELECT count(*) FROM {self.schema}.catalog_item{where};").strip())

    def last_checked(self, prefix: str | None = None) -> str | None:
        """Latest `checked_at` under this prefix (= last verified time; `replace` swaps the whole prefix, so every
        row of a batch shares the refresh time and MAX equals any row). No rows → None."""
        where = f" WHERE id LIKE {BD.lit(prefix + '%')}" if prefix else ""
        out = self.pg.run(f"SELECT max(checked_at) FROM {self.schema}.catalog_item{where};").strip()
        return out or None

    def get(self, item_id: str) -> dict | None:
        out = json.loads(self.pg.run(
            f"SELECT coalesce(jsonb_agg(jsonb_build_object("
            f"'id', id, 'expert', expert, 'item', item, 'summary', summary, 'category', category, "
            f"'source_url', source_url, 'status', status, 'requires', requires, 'extra', extra, "
            f"'checked_at', checked_at)), '[]'::jsonb) FROM {self.schema}.catalog_item "
            f"WHERE id = {BD.lit(item_id)};") or "[]")
        return out[0] if out else None

    def search(self, terms: list[tuple[str, int]], *, expert: str | None = None, limit: int = 60,
               per_expert: int | None = None) -> list[dict]:
        """`terms` are expanded, weighted search terms (see `catalog_aliases.expand`: `[(term, weight), …]`).
        Score = sum of the weights of matching terms, not the number of matching terms — brand terms weigh far
        more than concept terms, otherwise generic concept terms (「电量」 (charge level) expands to battery/power/energy/soc)
        pile up matches and push the real brand row out of the top (see the `catalog_aliases.py` docstring).
        Ties are broken by status, expert, item name.

        `per_expert` (default None = unlimited; a human reading `bin/gideon catalog search` wants one globally
        ranked flat list): when given, rows are partitioned by `expert`, ranked by `order` within each group,
        only the top `per_expert` kept, then truncated to `limit`. Experts' row counts are very uneven
        (`gideon-ha` ~5000 rows, others single digits to a few dozen) and zero-weight recall terms
        (`gateway.say.search_terms` n-grams) match broadly, so a plain `LIMIT` would be filled by the largest
        expert and small experts that belong in the candidate list would never make it
        (`gateway.say.candidate_experts` uses this)."""
        if not terms:
            return []
        hits = [f"(CASE WHEN search_text ILIKE {BD.lit('%' + t + '%')} THEN {int(w)} ELSE 0 END)" for t, w in terms]
        score = " + ".join(hits)
        ors = " OR ".join(f"search_text ILIKE {BD.lit('%' + t + '%')}" for t, _ in terms)
        where = f"({ors})"
        if expert:
            where += f" AND expert = {BD.lit(expert)}"
        order = f"score DESC, (status = 'enabled') DESC, (status = 'configured') DESC, expert, item"
        scored = f"SELECT *, ({score}) AS score FROM {self.schema}.catalog_item WHERE {where}"
        if per_expert:
            scored = (f"SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY expert ORDER BY {order}) AS rn "
                      f"FROM ({scored}) scored) ranked WHERE rn <= {int(per_expert)}")
        sql = (f"SELECT coalesce(jsonb_agg(jsonb_build_object("
               f"'id', id, 'expert', expert, 'item', item, 'summary', summary, 'category', category, "
               f"'status', status, 'requires', requires) ORDER BY {order}), '[]'::jsonb) "
               # The inner ORDER BY must match the outer jsonb_agg order exactly (not just score): LIMIT cuts
               # in the inner query, and among tied rows Postgres keeps arbitrary ones, so ordering only by
               # score could drop enabled/configured rows in a tie; the outer sort can't bring them back.
               f"FROM (SELECT * FROM ({scored}) capped ORDER BY {order} LIMIT {int(limit)}) s;")
        return json.loads(self.pg.run(sql) or "[]")


def load_db(root: Path | None = None) -> tuple[CatalogDb | None, str]:
    """`config/backlog.toml` under root (store = "db") → (CatalogDb, local host id); otherwise (None, "").
    ⛔ No new connection path: catalog and backlog share the gideon database and the same `[transport]`."""
    from ..config import REPO_ROOT
    conf = BD.load_conf(root or REPO_ROOT)
    if conf is None:
        return None, ""
    from ..hostid import host_id
    host = host_id()
    return CatalogDb(BD.pg_for(conf, host), conf.schema), host


def render_search(rows: list[dict], *, budget_bytes: int = SEARCH_BUDGET_BYTES) -> str:
    """One row per line, ≤ budget_bytes; over budget it truncates from the end and says how many are hidden."""
    if not rows:
        return "No matches (try other terms, or bin/gideon catalog show <id> for one item)"
    lines = []
    for r in rows:
        req = f"  requires: {r['requires']}" if r.get("requires") else ""
        lines.append(f"[{r['status']:10}] {r['id']:28} {r['item']} —— {r.get('summary', '')}{req}")
    out, used = [], 0
    for i, ln in enumerate(lines):
        b = len(ln.encode("utf-8")) + 1
        if used + b > budget_bytes:
            out.append(f"... {len(lines) - i} more not shown (add --expert or use narrower terms)")
            break
        out.append(ln)
        used += b
    return "\n".join(out)


def render_show(row: dict | None, item_id: str) -> str:
    if row is None:
        return f"No such item: {item_id}"
    extra = row.get("extra") or {}
    lines = [
        f"id       {row['id']}",
        f"expert   {row['expert']}",
        f"item     {row['item']}",
        f"status   {row['status']}",
        f"category {row.get('category', '')}",
        f"summary  {row.get('summary', '')}",
        f"requires {row.get('requires', '')}",
        f"source   {row.get('source_url', '')}",
        f"checked  {row.get('checked_at', '')}",
    ]
    if extra:
        lines.append(f"extra    {json.dumps(extra, ensure_ascii=False)}")
    return "\n".join(lines)
