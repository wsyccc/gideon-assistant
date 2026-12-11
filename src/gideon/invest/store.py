# -*- coding: utf-8 -*-
"""Recurring-buy trade store (NAS gideon DB `gideon.invest_trade`, migration 0015).
Unique key (message_id, seq); INSERT … ON CONFLICT DO NOTHING keeps it idempotent; after writing, rows are read back
by message_id and a count mismatch → UnknownWrite (⛔ do not retry).
The connection reuses backlogdb's Pg (psql subprocess, all values dollar-quoted)."""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit

ROOT = Path(__file__).resolve().parents[3]
COLS = ("message_id", "seq", "executed_at", "email_date", "account_type", "account_note", "symbol", "side",
        "quantity", "price", "amount", "currency", "fee", "flags", "raw_excerpt")
_NUM = ("quantity", "price", "amount", "fee")


class InvestError(Exception):
    pass


class UnknownWrite(InvestError):
    """Written but the read-back does not match: outcome unknown, ⛔ do not retry."""


def _v(col: str, v) -> str:
    if v is None or v == "":
        return "NULL" if col not in ("account_note", "flags", "raw_excerpt") else "''"
    if col in _NUM:
        return f"{float(v):.6f}"
    if col == "seq":
        return str(int(v))
    if col in ("executed_at", "email_date"):
        return f"{lit(v)}::timestamptz"
    return lit(v)


@dataclass
class Store:
    pg: BD.Pg
    schema: str = "gideon"

    def rows(self, where: str = "") -> list[dict]:
        cols = ", ".join(f"'{c}', t.{c}" for c in COLS)
        sql = (f"SELECT coalesce(jsonb_agg(jsonb_build_object({cols}) ORDER BY t.executed_at NULLS LAST, t.message_id, t.seq), '[]'::jsonb) "
               f"FROM {self.schema}.invest_trade t{where};")
        return json.loads(self.pg.run(sql) or "[]")

    def by_message(self, message_id: str) -> list[dict]:
        return self.rows(f" WHERE t.message_id = {lit(message_id)}")

    def has(self, message_id: str) -> bool:
        return bool(self.by_message(message_id))

    def record(self, message_id: str, trades: list[dict]) -> list[dict]:
        """Write one mail's trades (existing rows untouched) → read back that mail's rows; fewer than trades → UnknownWrite."""
        if not trades:
            return []
        for i, t in enumerate(trades):
            vals = {c: t.get(c) for c in COLS if c not in ("message_id", "seq")}
            cols = ["message_id", "seq", *vals]
            sql = (f"INSERT INTO {self.schema}.invest_trade ({', '.join(cols)}) VALUES "
                   f"({lit(message_id)}, {i}, {', '.join(_v(c, v) for c, v in vals.items())}) ON CONFLICT (message_id, seq) DO NOTHING;")
            self.pg.run(sql)
        got = self.by_message(message_id)
        if len(got) < len(trades):
            raise UnknownWrite(f"{message_id}: read back {len(got)} rows after write, expected {len(trades)}; outcome unknown, ⛔ do not write again")
        return got

    def summary(self, *, month: str = "", symbol: str = "", group: str = "month") -> list[dict]:
        """Totals by month / symbol: bought, sold, net invested (per currency). Month = executed_at, else email_date, in local time."""
        if group not in ("month", "symbol"):
            raise InvestError("group must be month / symbol")
        day = "coalesce(t.executed_at, t.email_date) AT TIME ZONE 'America/Vancouver'"
        w = ["t.side IS NOT NULL"]
        if month:
            w.append(f"to_char({day}, 'YYYY-MM') = {lit(month)}")
        if symbol:
            w.append(f"t.symbol = {lit(symbol.upper())}")
        key = f"coalesce(to_char({day}, 'YYYY-MM'), 'unknown')" if group == "month" else "coalesce(t.symbol, 'unknown')"
        sql = (f"SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.key, r.currency), '[]'::jsonb) FROM ("
               f"SELECT {key} AS key, coalesce(t.currency, '?') AS currency, count(*) AS trades, "
               f"coalesce(sum(t.amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_amount, "
               f"coalesce(sum(t.amount) FILTER (WHERE t.side = 'sell'), 0) AS sell_amount, "
               f"coalesce(sum(t.amount) FILTER (WHERE t.side = 'buy'), 0) - coalesce(sum(t.amount) FILTER (WHERE t.side = 'sell'), 0) AS net_invested, "
               f"count(*) FILTER (WHERE t.amount IS NULL) AS missing_amount "
               f"FROM {self.schema}.invest_trade t WHERE {' AND '.join(w)} GROUP BY 1, 2) r;")
        return json.loads(self.pg.run(sql) or "[]")


def default_store() -> Store | None:
    """This host's trade store connection; file mode / pytest → None (⛔ tests never touch the real DB)."""
    from ..hostid import host_id
    if "pytest" in sys.modules:
        return None
    conf = BD.load_conf(ROOT)
    if conf is None:
        return None
    return Store(BD.pg_for(conf, host_id(), appname="gideon-invest"), conf.schema)
