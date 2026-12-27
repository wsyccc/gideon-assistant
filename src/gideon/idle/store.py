# -*- coding: utf-8 -*-
"""Idle-item store (NAS gideon DB `gideon.idle_item`, migration 0013). The state flow exists only here (FLOW). Write pattern:
UPDATE … WHERE id AND rev=baseline AND status=old status RETURNING — someone changed it first / wrong state -> 0 rows -> Conflict, nothing written.
Read-back confirmation: `get()` after every write and compare the status. Connection reuses backlogdb's Pg (psql subprocess, SQL over stdin, all values dollar-quoted)."""
from __future__ import annotations

import json
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit

ROOT = Path(__file__).resolve().parents[3]
FLOW = {
    "registered": {"researched", "withdrawn"},
    # One-message selling (idle/sell.py): after registration in the Elsa DM the item goes straight to chatting for back-and-forth edits; only explicit owner approval -> approved.
    # Muse review with changes / unclear answer -> reviewing -> chatting (new preview version; owner approves again).
    "chatting": {"chatting", "approved", "withdrawn"},
    "researched": {"drafted", "researched", "withdrawn"},
    "drafted": {"approved", "revising", "researched", "withdrawn"},
    "revising": {"drafted", "researched", "withdrawn"},
    "approved": {"reviewing", "listed", "revising", "withdrawn"},
    # Publishing (idle/publish.py): reviewing = push photos / Muse review / wait for owner decision on edits; publishing = Muse told to publish,
    # waiting for the link read-back. Sub-steps in draft.publish.stage; -> listed can also come from the owner tapping a button after checking an unknown outcome.
    "reviewing": {"reviewing", "publishing", "listed", "revising", "chatting", "withdrawn"},
    "publishing": {"publishing", "listed", "withdrawn"},
    "listed": {"listed", "sold", "withdrawn"},
    "sold": set(),
    "withdrawn": set(),
}
COLS = ("id", "name", "folder", "status", "orig_price", "orig_currency", "fx", "orig_cad", "condition", "floor_cad",
        "notes", "research", "draft", "rev")


class IdleError(Exception):
    pass


class UnknownWrite(IdleError):
    """Written but read-back mismatched: outcome unknown, never rerun (connectors don't convert it to BeforeEffectError)."""


class Conflict(IdleError):
    """Baseline rev / old status mismatch (someone changed it first or the flow disallows it); nothing written."""


def _num(v) -> str:
    return "NULL" if v is None else f"{float(v):.2f}"


@dataclass
class Store:
    pg: BD.Pg
    schema: str = "gideon"

    def _sel(self, where: str) -> str:
        cols = ", ".join(f"'{c}', i.{c}" for c in COLS)
        return (f"SELECT coalesce(jsonb_agg(jsonb_build_object({cols}) ORDER BY i.created), '[]'::jsonb) "
                f"FROM {self.schema}.idle_item i{where};")

    def get(self, item_id: str) -> dict | None:
        got = json.loads(self.pg.run(self._sel(f" WHERE i.id = {lit(item_id)}")) or "[]")
        return got[0] if got else None

    def list(self, status: str = "") -> list[dict]:
        w = f" WHERE i.status = {lit(status)}" if status else ""
        return json.loads(self.pg.run(self._sel(w)) or "[]")

    def add(self, *, name: str, folder: str = "", orig_price: float | None = None, orig_currency: str | None = None,
            fx: dict | None = None, orig_cad: float | None = None, condition: str = "", floor_cad: float | None = None,
            notes: str = "", status: str = "registered", draft: dict | None = None) -> dict:
        """status: a new registration starts as registered (scheduled research) or chatting (Elsa selling chat, with a draft)."""
        if orig_currency not in (None, "CAD", "RMB"):
            raise IdleError(f"currency must be CAD / RMB: {orig_currency}")
        if status not in ("registered", "chatting"):
            raise IdleError(f"new registrations must be registered / chatting: {status}")
        iid = "idle-" + secrets.token_hex(4)
        self.pg.run(
            f"INSERT INTO {self.schema}.idle_item (id, name, folder, orig_price, orig_currency, fx, orig_cad, condition, "
            f"floor_cad, notes, status, draft) VALUES ({lit(iid)}, {lit(name)}, {lit(folder)}, {_num(orig_price)}, "
            f"{lit(orig_currency) if orig_currency else 'NULL'}, {lit(json.dumps(fx or {}, ensure_ascii=False))}::jsonb, "
            f"{_num(orig_cad)}, {lit(condition)}, {_num(floor_cad)}, {lit(notes)}, {lit(status)}, "
            f"{lit(json.dumps(draft or {}, ensure_ascii=False))}::jsonb);")
        row = self.get(iid)
        if not row or row["name"] != name or row["status"] != status:
            raise UnknownWrite(f"read-back after write mismatched ({iid}); outcome unknown, do not register again")
        return row

    def transition(self, item_id: str, to: str, *, expect: str | tuple = (), expect_rev: int | None = None, **fields) -> dict:
        """State transition + write research / draft / notes / floor_cad etc. at the same time. expect: current status must be one of these (guards concurrent clicks).
        expect_rev: the DB must still hold the version the caller read (required when writing a whole draft from an old read, otherwise someone's fresh write is overwritten)."""
        cur = self.get(item_id)
        if not cur:
            raise IdleError(f"no such item {item_id}")
        if expect_rev is not None and int(cur["rev"]) != int(expect_rev):
            raise Conflict(f"{item_id} was modified (rev {cur['rev']} != read {expect_rev}); nothing written")
        exp = (expect,) if isinstance(expect, str) else tuple(expect)
        if exp and cur["status"] not in exp:
            raise Conflict(f"{item_id} is now {cur['status']}, expected {'/'.join(exp)}")
        if to not in FLOW.get(cur["status"], set()):
            raise Conflict(f"{item_id}: {cur['status']} -> {to} is not in the state flow")
        sets = ["status = " + lit(to), "updated = now()", "rev = rev + 1"]
        for k, v in fields.items():
            if k in ("research", "draft"):
                sets.append(f"{k} = {lit(json.dumps(v, ensure_ascii=False))}::jsonb")
            elif k in ("notes", "condition", "name"):
                sets.append(f"{k} = {lit(v)}")
            elif k == "floor_cad":
                sets.append(f"floor_cad = {_num(v)}")
            else:
                raise IdleError(f"field {k} may not be changed")
        out = self.pg.run(f"UPDATE {self.schema}.idle_item SET {', '.join(sets)} WHERE id = {lit(item_id)} "
                          f"AND rev = {int(cur['rev'])} AND status = {lit(cur['status'])} RETURNING rev;").strip()
        if not out:
            raise Conflict(f"{item_id} was changed by someone else first (rev/status changed); nothing written")
        row = self.get(item_id)
        if not row or row["status"] != to:
            raise UnknownWrite(f"{item_id} read-back status after write is not {to}; outcome unknown, do not rerun")
        return row


def default_store() -> Store | None:
    """Local item-store connection; file mode / pytest -> None (tests never touch the real DB)."""
    from ..hostid import host_id
    if "pytest" in sys.modules:
        return None
    conf = BD.load_conf(ROOT)
    if conf is None:
        return None
    return Store(BD.pg_for(conf, host_id(), appname="gideon-idle"), conf.schema)
