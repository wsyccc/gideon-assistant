# -*- coding: utf-8 -*-
"""Knowledge cards' source of truth in the NAS gideon database (tables `gideon.knowledge` /
`gideon.knowledge_ops`; mirrors the backlog DB in `docs/design/backlog-db.md` and reuses its connection / outbox /
CAS machinery, ⛔ no reinvention).

This module is the DB layer only (row reads/writes, CAS, card_id); the state machine (which add / update is
valid) lives in `knowledge.py` — same split as `backlogdb.py`. Same gideon database, same `config/backlog.toml`
([transport] decides how each host connects, shared with backlog / catalog), different tables and a different
outbox dir (`knowledge/outbox` under the state dir, separate from `backlog/outbox`). Connection, the three error
classes (Unreachable / UnknownOutcome / SqlError) and CAS retries all reuse `backlogdb.Pg` / `backlogdb.Outbox` /
`backlogdb.lit` / `backlogdb.pg_for` / `backlogdb.load_conf`; see `docs/design/knowledge-db.md`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import backlogdb as BD

COLUMNS = ("id", "expert", "slug", "kind", "title", "summary", "verified", "tags", "body")


def card_id(expert: str, slug: str) -> str:
    return f"{expert}/{slug}"


def outbox_default() -> BD.Outbox:
    return BD.Outbox(BD.state_dir() / "knowledge" / "outbox")


def _row_sql(schema: str, where: str = "") -> str:
    cols = ", ".join(f"'{c}', k.{c}" for c in COLUMNS)
    return (f"SELECT coalesce(jsonb_agg(jsonb_build_object({cols}, 'rev', k.rev) ORDER BY k.expert, k.slug), "
            f"'[]'::jsonb) FROM {schema}.knowledge k{where};")


@dataclass
class Db:
    pg: BD.Pg
    schema: str = "gideon"
    host: str = ""

    def rows(self, expert: str = "") -> list[dict]:
        """All knowledge rows (dicts, with rev); with `expert`, only that expert's (read-only expert sessions
        recall their own domain without pulling the whole table)."""
        where = f" WHERE k.expert = {BD.lit(expert)}" if expert else ""
        return json.loads(self.pg.run(_row_sql(self.schema, where)) or "[]")

    def row(self, id_: str) -> dict | None:
        got = json.loads(self.pg.run(_row_sql(self.schema, f" WHERE k.id = {BD.lit(id_)}")) or "[]")
        return got[0] if got else None

    def apply(self, uid: str, base_rev: int, row: dict, verb: str) -> tuple[str, int | None]:
        """→ ("applied", new rev) / ("dup", None) / ("conflict", DB rev or None)."""
        data = {c: row[c] for c in COLUMNS}
        out = self.pg.run(f"SELECT {self.schema}.knowledge_apply({BD.lit(uid)}, {int(base_rev)}, "
                          f"{BD.lit(json.dumps(data, ensure_ascii=False))}::jsonb, {BD.lit(verb)}, "
                          f"{BD.lit(self.host)});").strip()
        kind, _, n = out.partition(":")
        if kind not in ("applied", "dup", "conflict"):
            raise BD.UnknownOutcome(f"knowledge_apply returned something unparseable: {out[:120]}")
        return kind, (int(n) if n.isdigit() else None)

    def applied(self, uid: str) -> bool:
        return self.pg.run(f"SELECT count(*) FROM {self.schema}.knowledge_ops WHERE uid = {BD.lit(uid)};").strip() == "1"
