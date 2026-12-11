# -*- coding: utf-8 -*-
"""Shared copy of dispatch's blocked / unverified marks: table `dispatch_park` in the NAS gideon DB.

The local state dir's `blocked/<id>.json` remains (single host, works offline); in DB mode park / unpark also write this table,
and `parked_ids()` takes the union — a block marked on host A is visible to dispatch on host B, so items depending on it are refused/skipped there too.
File mode (tests / temp dirs) has no shared copy; `for_root` returns None.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import backlogdb as BD


#: Shape of the park timestamp (`R.now_utc().isoformat(timespec="seconds")`, always UTC -> string order = time order)
AT_RE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00$"


def _gen(t: str) -> str:
    """SQL: the gen in a row's outcome (missing / non-numeric -> -1)."""
    return f"(CASE WHEN coalesce({t}.outcome->>'gen', '') ~ '^[0-9]+$' THEN ({t}.outcome->>'gen')::int ELSE -1 END)"


@dataclass
class SharedPark:
    pg: BD.Pg
    schema: str = "gideon"
    host: str = ""

    def put(self, item: str, payload: dict) -> bool:
        """Insert / overwrite a row -> whether this payload actually landed (blocked by a newer row -> False)."""
        return item in self.pg.run(
            f"INSERT INTO {self.schema}.dispatch_park (item, host, outcome) VALUES ({BD.lit(item)}, "
            f"{BD.lit(self.host)}, {BD.lit(json.dumps(payload, ensure_ascii=False))}::jsonb) "
            f"ON CONFLICT (item) DO UPDATE SET host = EXCLUDED.host, outcome = EXCLUDED.outcome, at = now() "
            # gen never goes backwards: a late write with an older gen can't overwrite a newer gen; same gen -> overwrite (no wall-clock compare);
            # only when neither side has gen (legacy format) compare timestamps; invalid old timestamp -> overwrite. Same rule as dispatch._newer_or_same
            f"WHERE {_gen('EXCLUDED')} > {_gen(old := self.schema + '.dispatch_park')} "
            f"OR ({_gen('EXCLUDED')} = {_gen(old)} AND ({_gen('EXCLUDED')} >= 0 "
            f"OR NOT (coalesce({old}.outcome->>'at', '') ~ {BD.lit(AT_RE)}) "
            f"OR EXCLUDED.outcome->>'at' >= {old}.outcome->>'at')) RETURNING item;")

    def delete(self, item: str) -> None:
        self.pg.run(f"DELETE FROM {self.schema}.dispatch_park WHERE item = {BD.lit(item)};")

    def ids(self) -> set[str]:
        return set(self.marks())

    def marks(self) -> dict[str, tuple[str, int | None, str]]:
        """item -> (park time `at`, empty if missing; `gen` = reopen count known at park time, None for legacy marks;
        `sig` = md5 of the whole outcome, used by `delete_if_at` for compare-and-delete)."""
        out = self.pg.run(f"SELECT item || '|' || coalesce(outcome->>'at', '') || '|' || coalesce(outcome->>'gen', '') "
                          f"|| '|' || md5(outcome::text) FROM {self.schema}.dispatch_park;")
        res: dict[str, tuple[str, int | None, str]] = {}
        for x in out.splitlines():
            r = x.strip().split("|")
            if r and r[0]:
                r += [""] * (4 - len(r))
                res[r[0]] = (r[1], int(r[2]) if r[2].isdigit() else None, r[3])
        return res

    def delete_if_at(self, item: str, sig: str) -> None:
        """Compare-and-delete: delete only if the whole outcome still matches what was read (`marks()` sig); a re-park after the read (even in the same second) survives."""
        if not sig:
            raise ValueError("delete_if_at needs the sig read by marks()")
        self.pg.run(f"DELETE FROM {self.schema}.dispatch_park WHERE item = {BD.lit(item)} "
                    f"AND md5(outcome::text) = {BD.lit(sig)};")


def for_root(root: Path, host: str | None = None) -> SharedPark | None:
    """DB mode -> SharedPark; file mode -> None. Host without a registered transport -> BD.DbError."""
    conf = BD.load_conf(root)
    if conf is None:
        return None
    if host is None:
        from ..hostid import host_id
        host = host_id()
    return SharedPark(BD.pg_for(conf, host), conf.schema, host)
