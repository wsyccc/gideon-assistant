# -*- coding: utf-8 -*-
"""Atomic claim of family messages (design: docs/design/msg-entry-claim.md).

When the Gmail fallback round and the klasso-watch round overlap, both look up the processing record, find nothing and each push (no claim between lookup and record). Claim before pushing:
- source of truth = NAS PG `gideon.msgentry_claim` (event_key unique, migration 0033): claim with `INSERT … ON CONFLICT DO NOTHING`;
  an expired pushing (claiming process crashed) is taken over via `FOR UPDATE SKIP LOCKED`; the same source with the same request_id again (crashed mid-push last round) = still its own.
  One table for all three machines (⛔ file locks / in-process decisions).
- Pushed → `done` (kept KEEP_DAYS; the other path then doesn't push); `klasso.body:` keys carry no time, so after `BODY_SAME_S` (= the processing record's
  MSG_NEAR_S) a done one no longer counts as the same message — a teacher resending the same line next day in the same conversation is pushed, the key can be reclaimed; not pushed (branch not finished) → `release` deletes the pushing row; half pushed (some recipients)
  keeps pushing for its own next round to finish with the same id (others take over only after expiry).
- DB unreachable / result unknown → `claim` returns None: the caller proceeds the old way (processing-record snippets) — push more, never less.
- Tests / dry-run use `MemoryClaims` (in-process, one lock simulating the unique constraint).
event_key uses the same prefixes as processing-record keys (`ledger.PREFIXES`) + `klasso.body:<conversation>:<body fingerprint>` (both paths can compute it: Klasso from the API message text,
Gmail from the full text of that message in the notification mail, `body_event_key`)."""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ledger as L

TTL_S = 1800                    # a pushing claim with no result for this long counts as crashed (one push + readback is far shorter; Gmail runs every 10 min, klasso every 15)
KEEP_DAYS = L.KEEP_DAYS         # how long done is kept (same as the processing record)
BODY_SAME_S = L.MSG_NEAR_S      # klasso.body: keys (conversation + body, no time): how long a done one counts as the same message; after that = a resend, can be reclaimed
_BODY = "klasso.body:"
PREFIXES = (*L.PREFIXES, "klasso.body:")
_KEY_OK = re.compile(r"^(?:%s)\S" % "|".join(re.escape(p) for p in PREFIXES))


class ClaimError(ValueError):
    """Unknown key prefix (⛔ claiming into a key nobody can find)."""


def check_key(k: str) -> str:
    if not _KEY_OK.match(str(k)):
        raise ClaimError(f"unknown claim key prefix: {k!r} (only {', '.join(PREFIXES)})")
    return str(k)


def body_event_key(conv: str, text: str) -> str:
    """Claim key of one Klasso conversation message: conversation + fingerprint of the normalised full text. Too short to tell (`ledger.body_key` empty) / over the comparison limit (after truncation
    two different long messages would collide) / no conversation → "" (no claim, old way). Gmail (full text of the message in the notification mail) and klasso-watch (API text) use the same algorithm."""
    n = L.norm(text)
    if not conv or len(n) < L.SNIP_MIN or len(n) > L.BODY_CAP:
        return ""
    return f"klasso.body:{conv}:{hashlib.sha256(n.encode()).hexdigest()[:24]}"


def reclaimable(key: str, rec: dict, t: float, owner: str, rid: str) -> bool:
    """Whether (owner, rid) can claim this row over: an expired pushing / its own pushing with the same id / a klasso.body: done older than BODY_SAME_S."""
    if rec["state"] == "pushing":
        return rec["exp"] < t or mine(rec, owner, rid)
    return key.startswith(_BODY) and rec.get("done_at", t) < t - BODY_SAME_S


def mine(rec: dict | None, owner: str, rid: str) -> bool:
    return bool(rec) and rec.get("owner") == owner and rec.get("rid") == rid


def taken_by_others(got: dict | None, keys, owner: str, rid: str) -> list[str]:
    """Keys in the claim result held by someone else (another source, or the same source with another request_id = another mail / push). got = None (DB unavailable) → []."""
    if got is None:
        return []
    return [k for k in keys if got.get(k) and not mine(got.get(k), owner, rid)]


# ---------------------------------------------------------------- in-process (tests / dry-run)

@dataclass
class MemoryClaims:
    """One lock simulates the DB unique constraint; now is injectable (to test takeover on expiry)."""
    now: callable = time.time
    rows: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def claim(self, keys, *, owner: str, rid: str, ttl_s: float = TTL_S) -> dict | None:
        keys = [check_key(k) for k in dict.fromkeys(keys)]
        with self.lock:
            t = self.now()
            for k in keys:
                r = self.rows.get(k)
                if r is None or reclaimable(k, r, t, owner, rid):
                    self.rows[k] = {"owner": owner, "rid": rid, "state": "pushing", "exp": t + ttl_s}
            return {k: {x: self.rows[k][x] for x in ("owner", "rid", "state")} for k in keys}

    def done(self, keys, *, owner: str, rid: str) -> bool:
        """→ True if every key is still own and recorded; False if any was taken over (by someone else after expiry) / never claimed."""
        keys, n = list(dict.fromkeys(keys)), 0
        with self.lock:
            for k in keys:
                r = self.rows.get(k)
                if mine(r, owner, rid):                    # as PG: done_at records only the first time (⛔ a dup re-record pushing back the BODY_SAME_S window)
                    r.update(state="done", done_at=r.get("done_at") or self.now())
                    n += 1
        return n == len(keys)

    def release(self, keys, *, owner: str, rid: str) -> bool:
        with self.lock:
            for k in keys:
                r = self.rows.get(k)
                if mine(r, owner, rid) and r["state"] == "pushing":
                    del self.rows[k]
        return True


# ---------------------------------------------------------------- NAS PG

def _arr(keys) -> str:
    from ..dev.backlogdb import lit
    return "ARRAY[" + ", ".join(lit(k) for k in keys) + "]::text[]"


@dataclass
class PgClaims:
    """`gideon.msgentry_claim` (migration 0033). pg = backlogdb.Pg (psql, SQL via stdin); one transaction per action."""
    pg: object
    schema: str = "gideon"
    log: callable = print

    @property
    def t(self) -> str:
        return f"{self.schema}.msgentry_claim"

    def claim_sql(self, keys, owner: str, rid: str, ttl_s: float) -> str:
        from ..dev.backlogdb import lit
        a, o, r, ttl = _arr(keys), lit(owner), lit(rid), f"make_interval(secs => {float(ttl_s):g})"
        return "\n".join([
            "BEGIN;",
            f"INSERT INTO {self.t} (event_key, owner, rid, state, expires_at) SELECT k, {o}, {r}, 'pushing', now() + {ttl} "
            f"FROM unnest({a}) AS k ON CONFLICT (event_key) DO NOTHING;",
            # take over: an expired pushing (claiming process crashed) / one left by our own same request_id last round / a klasso.body: done older than BODY_SAME_S (resend);
            # rows someone is holding are skipped (⛔ waiting on their lock). Same rules as MemoryClaims / reclaimable
            f"UPDATE {self.t} t SET owner = {o}, rid = {r}, state = 'pushing', done_at = NULL, claimed_at = now(), "
            f"expires_at = now() + {ttl} "
            f"FROM (SELECT event_key FROM {self.t} WHERE event_key = ANY({a}) AND ((state = 'pushing' "
            f"AND (expires_at < now() OR (owner = {o} AND rid = {r}))) OR (state = 'done' AND event_key LIKE {lit(_BODY + "%")} "
            f"AND done_at < now() - make_interval(secs => {float(BODY_SAME_S):g}))) FOR UPDATE SKIP LOCKED) c "
            f"WHERE t.event_key = c.event_key;",
            f"SELECT coalesce(json_agg(json_build_object('k', event_key, 'owner', owner, 'rid', rid, 'state', state)), '[]') "
            f"FROM {self.t} WHERE event_key = ANY({a});",
            f"DELETE FROM {self.t} WHERE claimed_at < now() - interval '{KEEP_DAYS} days';",
            "COMMIT;",
        ])

    def claim(self, keys, *, owner: str, rid: str, ttl_s: float = TTL_S) -> dict | None:
        from ..dev import backlogdb as BD
        keys = [check_key(k) for k in dict.fromkeys(keys)]
        if not keys:
            return {}
        try:
            out = self.pg.run(self.claim_sql(keys, owner, rid, ttl_s))
            rows = json.loads((out or "").strip().splitlines()[0] if (out or "").strip() else "[]")
        except (BD.DbError, ValueError, IndexError) as e:   # unreachable / result unknown / unparseable: count as cannot claim (old way, push more never less)
            self.log(f"claim table unavailable ({type(e).__name__}): {str(e)[:120]}, using the processing record the old way")
            return None
        return {r["k"]: {"owner": r["owner"], "rid": r["rid"], "state": r["state"]} for r in rows if r.get("k") in keys}

    def _set(self, sql: str, what: str) -> bool:
        from ..dev import backlogdb as BD
        try:
            self.pg.run(sql)
            return True
        except BD.DbError as e:                    # done not recorded: after pushing expires the other path may push again (it still has the processing-record snippets); log only
            self.log(f"claim table: {what} not recorded ({type(e).__name__}): {str(e)[:120]}")
            return False

    def done(self, keys, *, owner: str, rid: str) -> bool:
        """→ True if every key is still own and recorded. Mismatches (taken over after expiry / never claimed) log a line and return False: both sides may have pushed."""
        from ..dev import backlogdb as BD
        from ..dev.backlogdb import lit
        keys = list(dict.fromkeys(check_key(k) for k in keys))
        if not keys:
            return True
        try:
            out = self.pg.run(f"WITH u AS (UPDATE {self.t} SET state = 'done', done_at = coalesce(done_at, now()) "
                              f"WHERE event_key = ANY({_arr(keys)}) AND owner = {lit(owner)} AND rid = {lit(rid)} RETURNING 1) "
                              f"SELECT count(*) FROM u;")
            n = int((out or "0").strip().splitlines()[0])
        except (BD.DbError, ValueError, IndexError) as e:  # done not recorded: after pushing expires the other path may push again (it still has the processing-record snippets); log only
            self.log(f"claim table: pushed mark not recorded ({type(e).__name__}): {str(e)[:120]}")
            return False
        if n < len(keys):
            self.log(f"claim table: pushed mark matched only {n}/{len(keys)} keys ({owner} {rid}): taken over after expiry or never claimed, the same message may have been pushed twice")
        return n == len(keys)

    def release(self, keys, *, owner: str, rid: str) -> bool:
        from ..dev.backlogdb import lit
        keys = [check_key(k) for k in keys]
        return not keys or self._set(
            f"DELETE FROM {self.t} WHERE event_key = ANY({_arr(keys)}) AND owner = {lit(owner)} AND rid = {lit(rid)} "
            f"AND state = 'pushing';", "release")


def default_claims() -> PgClaims | None:
    """The claim table on the NAS gideon DB as seen from this machine; file mode / pytest / unreadable config (no [db], machine not registered, broken toml) → None (old way,
    ⛔ keeping watchers from starting; ⛔ tests touching the real DB)."""
    from ..dev import backlogdb as BD
    from ..hostid import host_id
    if "pytest" in sys.modules:
        return None
    try:
        conf = BD.load_conf(Path(__file__).resolve().parents[3])
        if conf is None:
            return None
        return PgClaims(BD.pg_for(conf, host_id(), appname="gideon-msgentry"), conf.schema)
    except (BD.DbError, OSError, ValueError, KeyError) as e:
        print(f"cannot read claim table config ({type(e).__name__}): {str(e)[:120]}, not claiming, using the processing record the old way")
        return None
