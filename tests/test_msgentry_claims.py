# -*- coding: utf-8 -*-
"""Atomic claiming of family messages (msgentry/claims.py + migration 0033).
Real-DB tests use a throwaway PG (tests/pgtmp.py): of two connections claiming the same key only one gets it; takeover after expiry; done / release; DB unavailable = None.
Claim node of the entry graph: held by another source → no push; concurrent replay (both past lookup) pushes once. Each test comment states what turns it red."""
from __future__ import annotations

import threading

import pytest

from gideon.dev import backlogdb as BD
from gideon.msgentry import claims as C, flow as MF, ledger as L

K = "klasso.body:conv.01ABCDEFGH:0123456789abcdef01234567"


def test_body_event_key_same_for_email_and_api_text():
    # Red if: the API text and the notification-mail full text of one message (newlines / zero-width space / curly quotes differ) give different claim keys (the two paths don't recognise each other)
    api = "Dear Families,\nWe’re excited to share some good news! Please bring a water bottle tomorrow."
    mail = "Dear Families,\n​\r\nWe're excited to share some good news!  Please bring a water bottle tomorrow."
    k = C.body_event_key("conv.01ABCDEFGH", api)
    assert k.startswith("klasso.body:conv.01ABCDEFGH:") and k == C.body_event_key("conv.01ABCDEFGH", mail)
    assert C.body_event_key("conv.01ABCDEFGH", api + " Thanks") != k                 # a correction appended = a different message
    assert C.body_event_key("conv.other", api) != k                                    # same sentence in another conversation = a different message
    assert C.body_event_key("conv.01ABCDEFGH", "OK thanks") == ""                     # too short: not claimed
    assert C.body_event_key("conv.01ABCDEFGH", "x" * (L.BODY_CAP + 1)) == ""           # over the comparison cap: not claimed
    assert C.body_event_key("", api) == ""


def test_memory_claims_unique_expiry_and_self_retake():
    # Red if: claimable while someone else holds it / an expired pushing can't be taken over / own pushing from last round (same id) seen as another's / an expired done also taken
    t = [1000.0]
    cl = C.MemoryClaims(now=lambda: t[0])
    got = cl.claim([K], owner="gmail-watch", rid="gmail-a")
    assert got[K]["owner"] == "gmail-watch" and C.taken_by_others(got, [K], "gmail-watch", "gmail-a") == []
    got = cl.claim([K], owner="klasso-watch", rid="klasso-1")
    assert C.taken_by_others(got, [K], "klasso-watch", "klasso-1") == [K]
    assert C.taken_by_others(cl.claim([K], owner="gmail-watch", rid="gmail-a"), [K], "gmail-watch", "gmail-a") == []
    t[0] += C.TTL_S + 1                                                    # the claiming process crashed: others take over after expiry
    assert C.taken_by_others(cl.claim([K], owner="klasso-watch", rid="klasso-1"), [K], "klasso-watch", "klasso-1") == []
    cl.done([K], owner="klasso-watch", rid="klasso-1")
    t[0] += C.TTL_S * 10                                                   # done is not taken within BODY_SAME_S (the other path then doesn't push)
    assert C.taken_by_others(cl.claim([K], owner="gmail-watch", rid="gmail-a"), [K], "gmail-watch", "gmail-a") == [K]
    cl.release([K], owner="klasso-watch", rid="klasso-1")                  # done is not released
    assert cl.rows[K]["state"] == "done"
    with pytest.raises(C.ClaimError):
        cl.claim(["foo:bar"], owner="x", rid="y")


# ---------------------------------------------------------------- real DB (throwaway PG)

@pytest.fixture
def cdb(pgdb):
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and "0033_msgentry_claim.sql" in pending
    return c, name


def test_pg_claim_unique_done_release(cdb):
    # Red if: ON CONFLICT doesn't stop the second claimer / done not recorded / release deletes a done row or someone else's / gideon_rw lacks permission
    c, name = cdb
    pg = c.pg("gideon_rw", name)
    a, b = C.PgClaims(pg), C.PgClaims(pg)
    assert C.taken_by_others(a.claim([K], owner="gmail-watch", rid="gmail-a"), [K], "gmail-watch", "gmail-a") == []
    assert C.taken_by_others(b.claim([K], owner="klasso-watch", rid="s1"), [K], "klasso-watch", "s1") == [K]
    assert b.release([K], owner="klasso-watch", rid="s1")                  # not its row: can't delete
    assert c.sql("gideon_admin", name, f"SELECT owner || '|' || state FROM gideon.msgentry_claim WHERE event_key = '{K}';") == \
        "gmail-watch|pushing"
    assert a.done([K], owner="gmail-watch", rid="gmail-a")
    assert a.release([K], owner="gmail-watch", rid="gmail-a")              # done is not released
    assert c.sql("gideon_admin", name, f"SELECT state FROM gideon.msgentry_claim WHERE event_key = '{K}';") == "done"
    k2 = K[:-1] + "9"
    a.claim([k2], owner="gmail-watch", rid="gmail-b")
    a.release([k2], owner="gmail-watch", rid="gmail-b")
    assert c.sql("gideon_admin", name, f"SELECT count(*) FROM gideon.msgentry_claim WHERE event_key = '{k2}';") == "0"


def test_pg_expired_pushing_taken_over_and_self_retake(cdb):
    # Red if: an expired pushing (claimer crashed) blocks the other path forever / same source, same request_id retry blocked by its own row
    c, name = cdb
    pg = c.pg("gideon_rw", name)
    a = C.PgClaims(pg)
    a.claim([K], owner="gmail-watch", rid="gmail-a", ttl_s=600)
    assert C.taken_by_others(a.claim([K], owner="gmail-watch", rid="gmail-a"), [K], "gmail-watch", "gmail-a") == []
    c.sql("gideon_admin", name, "UPDATE gideon.msgentry_claim SET expires_at = now() - interval '1 second';")
    got = a.claim([K], owner="klasso-watch", rid="s1")
    assert got[K]["owner"] == "klasso-watch" and got[K]["state"] == "pushing"


def test_pg_concurrent_claim_only_one_wins(cdb):
    # Red if: two processes (two psql connections) claiming the same key both get it (no atomic claim between check and record)
    c, name = cdb
    wins, barrier = [], threading.Barrier(6)

    def go(i):
        cl = C.PgClaims(c.pg("gideon_rw", name))
        barrier.wait()
        got = cl.claim([K], owner=f"src{i}", rid=f"r{i}")
        if not C.taken_by_others(got, [K], f"src{i}", f"r{i}"):
            wins.append(i)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(wins) == 1


def test_pg_unreachable_is_none_not_raise():
    # Red if: claim raises when the DB is unreachable and aborts the round (should return None and take the old path: extra push rather than none) / done failure raises
    def boom(*a, **k):
        raise FileNotFoundError("psql")
    cl = C.PgClaims(BD.Pg(["psql"], runner=boom), log=lambda m: None)
    assert cl.claim([K], owner="gmail-watch", rid="r") is None
    assert cl.done([K], owner="gmail-watch", rid="r") is False


def test_default_claims_none_under_pytest():
    # Red if: tests get the real claim table (network / production DB write)
    assert C.default_claims() is None


# ---------------------------------------------------------------- claiming in the entry graph

def _run(src, rid, claims, lg, pushes, gate=None, ok=True):
    def push(t, b):
        if gate is not None:
            gate.wait()
        pushes.append((src, t))
        return ok
    return MF.run({"source": src, "keys": [f"gmail.msg:<{rid}>" if src == "gmail-watch" else f"klasso.msg:{rid}"],
                   "msg_keys": [f"gmail.msg:<{rid}>" if src == "gmail-watch" else f"klasso.msg:{rid}"], "rid": rid,
                   "claims": [K]}, base={"title": f"{src} 摘要", "text": "正文"}, push=push, ledger=lg, claims=claims)


def test_entry_concurrent_rounds_push_once():
    # Red if: an overlapping Gmail fallback round and klasso-watch round (both past lookup, both found no record) each push
    cl, lg, pushes = C.MemoryClaims(), L.memory_ledger(now=1000), []
    barrier = threading.Barrier(2)
    outs = {}

    def side(src, rid):
        barrier.wait()
        outs[src] = _run(src, rid, cl, lg, pushes)["result"]
    ts = [threading.Thread(target=side, args=a) for a in (("gmail-watch", "gmail-a"), ("klasso-watch", "msg.1"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(pushes) == 1 and sorted(outs.values()) in (["claimed", "pushed"], ["busy", "pushed"])   # the latecomer: already pushed / still pushing
    assert list(cl.rows.values())[0]["state"] == "done"


def test_entry_claim_release_on_retry_keep_on_partial():
    # Red if: an unfinished branch (nothing pushed) keeps the claim → the other path waits 30 minutes; released after a half push → the other path re-sends to those already reached
    cl, lg = C.MemoryClaims(), L.memory_ledger(now=1000)
    out = MF.run({"source": "gmail-watch", "keys": ["gmail.msg:<a>"], "msg_keys": ["gmail.msg:<a>"], "rid": "gmail-a", "claims": [K]},
                 base={"title": "t", "text": "b"}, push=lambda t, b: True, ledger=lg, claims=cl, convo_fn=lambda it: None)
    assert out["result"] == "retry" and K not in cl.rows
    out = _run("gmail-watch", "gmail-a", cl, lg, [], ok=False)
    assert out["result"] == "partial" and cl.rows[K]["state"] == "pushing"
    assert _run("klasso-watch", "msg.1", cl, lg, [])["result"] == "busy"      # other side not finished: check next round, never assume it was pushed
    assert _run("gmail-watch", "gmail-a", cl, lg, [])["result"] == "pushed" and cl.rows[K]["state"] == "done"


def test_entry_claims_unavailable_falls_back():
    # Red if: nothing is pushed when the claim table is unreachable (should push via the old path: extra rather than none)
    class Down:
        def claim(self, *a, **k):
            return None

        def done(self, *a, **k):                         # as PgClaims: failing to record done just returns False
            return False
    pushes = []
    assert _run("gmail-watch", "gmail-a", Down(), L.memory_ledger(now=1000), pushes)["result"] == "pushed" and len(pushes) == 1


# ---------------------------------------------------------------- regression locks: review round 1

def test_memory_body_done_reclaimable_after_same_window_other_keys_not():
    # Red if: klasso.body: keys have no time and done is kept 60 days, so a teacher resending the same sentence in the same conversation next day is blocked and lost;
    # keys with ids (gmail.msg:) done past the window are also taken over
    t = [1000.0]
    cl = C.MemoryClaims(now=lambda: t[0])
    other = "gmail.msg:<a@x>"
    cl.claim([K, other], owner="klasso-watch", rid="s1")
    cl.done([K, other], owner="klasso-watch", rid="s1")
    t[0] += C.BODY_SAME_S - 60
    assert C.taken_by_others(cl.claim([K], owner="gmail-watch", rid="g1"), [K], "gmail-watch", "g1") == [K]
    t[0] += 120
    got = cl.claim([K, other], owner="gmail-watch", rid="g2")
    assert got[K] == {"owner": "gmail-watch", "rid": "g2", "state": "pushing"} and got[other]["owner"] == "klasso-watch"


def test_pg_body_done_reclaimable_after_same_window(cdb):
    # Red if: the DB lags the same rule (MemoryClaims allows, PG still blocks) / a done within the window taken / taken over without reverting to pushing
    c, name = cdb
    pg = c.pg("gideon_rw", name)
    a = C.PgClaims(pg)
    other = "gmail.msg:<a@x>"
    a.claim([K, other], owner="klasso-watch", rid="s1")
    a.done([K, other], owner="klasso-watch", rid="s1")
    assert C.taken_by_others(a.claim([K], owner="gmail-watch", rid="g1"), [K], "gmail-watch", "g1") == [K]
    c.sql("gideon_admin", name, f"UPDATE gideon.msgentry_claim SET done_at = now() - make_interval(secs => {C.BODY_SAME_S + 60});")
    got = a.claim([K, other], owner="gmail-watch", rid="g2")
    assert got[K] == {"owner": "gmail-watch", "rid": "g2", "state": "pushing"} and got[other]["owner"] == "klasso-watch"
    assert c.sql("gideon_admin", name, f"SELECT coalesce(done_at::text, 'null') FROM gideon.msgentry_claim WHERE event_key = '{K}';") == "null"


def test_entry_unknown_claim_outcome_still_marks_done():
    # Red if: claim outcome unknown (psql timeout, INSERT may have committed), pushed, then neither done nor released, leaving an orphan pushing that the other path re-pushes after expiry
    class Unknown:
        def __init__(self):
            self.done_calls = []

        def claim(self, *a, **k):
            return None

        def done(self, keys, *, owner, rid):
            self.done_calls.append((list(keys), owner, rid))
            return True

        def release(self, *a, **k):
            raise AssertionError("what wasn't claimed isn't released")
    u, pushes = Unknown(), []
    assert _run("gmail-watch", "gmail-a", u, L.memory_ledger(now=1000), pushes)["result"] == "pushed" and len(pushes) == 1
    assert u.done_calls == [([K], "gmail-watch", "gmail-a")]


def test_default_claims_config_error_is_none(monkeypatch):
    # Red if: config/backlog.toml lacks [db] / host not registered / broken toml raises out and gmail-watch can't start (should skip claiming, old path)
    import types
    monkeypatch.setattr(C, "sys", types.SimpleNamespace(modules={}))
    for err in (BD.DbError("no [db]"), ValueError("bad toml"), KeyError("transport")):
        def boom(*a, e=err, **k):
            raise e
        monkeypatch.setattr(BD, "load_conf", boom)
        assert C.default_claims() is None


# ---------------------------------------------------------------- regression locks: review round 2

def test_entry_node_raises_after_claim_settles():
    # Red if: a node raising after the claim (record busy / branch / push) leaves the row pushing forever: unpushed ones keep others busy until expiry; pushed ones without done
    # get taken over after expiry and pushed again
    cl, lg = C.MemoryClaims(), L.memory_ledger(now=1000)

    def convo_boom(it):
        raise L.LedgerBusy("lock busy")
    with pytest.raises(L.LedgerBusy):
        MF.run({"source": "gmail-watch", "keys": ["gmail.msg:<a>"], "msg_keys": ["gmail.msg:<a>"], "rid": "gmail-a", "claims": [K]},
               base={"title": "t", "text": "b"}, push=lambda t, b: True, ledger=lg, claims=cl, convo_fn=convo_boom)
    assert K not in cl.rows                                                 # not pushed yet: released
    pushed = []

    @__import__("contextlib").contextmanager
    def lg_busy_after_push():
        if pushed:
            raise L.LedgerBusy("lock busy")
        with lg() as x:
            yield x
    with pytest.raises(L.LedgerBusy):
        MF.run({"source": "gmail-watch", "keys": ["gmail.msg:<a>"], "msg_keys": ["gmail.msg:<a>"], "rid": "gmail-a", "claims": [K]},
               base={"title": "t", "text": "b"}, push=lambda t, b: pushed.append(t) or True, ledger=lg_busy_after_push, claims=cl)
    assert pushed and cl.rows[K]["state"] == "done"                         # pushed, ledger busy while recording: claim still marked done

    def push_dies(t, b):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        MF.run({"source": "gmail-watch", "keys": ["gmail.msg:<b>"], "msg_keys": ["gmail.msg:<b>"], "rid": "gmail-b", "claims": [K[:-1] + "8"]},
               base={"title": "t", "text": "b"}, push=push_dies, ledger=lg, claims=cl)
    assert cl.rows[K[:-1] + "8"]["state"] == "pushing"                      # died mid-push, unknown: left for the same id to complete


def test_entry_dup_marks_leftover_claim_done():
    # Red if: pushed and recorded but crashed before done; later rounds take dup without marking done, and after expiry another notification mail of it takes over and pushes
    cl, lg = C.MemoryClaims(), L.memory_ledger(now=1000)
    assert _run("gmail-watch", "gmail-a", cl, lg, [])["result"] == "pushed"
    cl.rows[K]["state"] = "pushing"                                         # simulate done not recorded
    assert _run("gmail-watch", "gmail-a", cl, lg, [])["result"] == "dup" and cl.rows[K]["state"] == "done"


def test_pg_done_after_takeover_reports_lost(cdb):
    # Red if: after another takes over an expired claim, our done still returns True with no log, so nobody knows both pushed
    c, name = cdb
    logs = []
    a = C.PgClaims(c.pg("gideon_rw", name), log=logs.append)
    a.claim([K], owner="gmail-watch", rid="gmail-a")
    c.sql("gideon_admin", name, "UPDATE gideon.msgentry_claim SET expires_at = now() - interval '1 second';")
    a.claim([K], owner="klasso-watch", rid="s1")
    assert a.done([K], owner="gmail-watch", rid="gmail-a") is False and "0/1" in logs[-1]
    assert a.done([K], owner="klasso-watch", rid="s1") is True
    assert c.sql("gideon_admin", name, f"SELECT owner || '|' || state FROM gideon.msgentry_claim WHERE event_key = '{K}';") == "klasso-watch|done"


# ---------------------------------------------------------------- regression locks: review round 3

def test_memory_done_keeps_first_time_and_dedupes_keys():
    # Red if: MemoryClaims refreshes done_at on every done (dup re-records push the resend window back; PG coalesce does not) / duplicate keys return False
    t = [1000.0]
    cl = C.MemoryClaims(now=lambda: t[0])
    cl.claim([K], owner="gmail-watch", rid="g")
    assert cl.done([K, K], owner="gmail-watch", rid="g") is True
    t[0] += C.BODY_SAME_S - 60
    cl.done([K], owner="gmail-watch", rid="g")
    t[0] += 120
    assert C.taken_by_others(cl.claim([K], owner="klasso-watch", rid="s"), [K], "klasso-watch", "s") == []


def test_entry_unknown_claim_then_crash_after_push_marks_done():
    # Red if: claim outcome unknown (claim returns None), the ledger raises after the push, crash cleanup can't find the keys and a committed pushing row is left
    class Unknown:
        def __init__(self):
            self.done_calls = []

        def claim(self, *a, **k):
            return None

        def done(self, keys, *, owner, rid):
            self.done_calls.append(list(keys))
            return True
    u, lg, pushed = Unknown(), L.memory_ledger(now=1000), []

    @__import__("contextlib").contextmanager
    def busy_after_push():
        if pushed:
            raise L.LedgerBusy("lock busy")
        with lg() as x:
            yield x
    with pytest.raises(L.LedgerBusy):
        MF.run({"source": "gmail-watch", "keys": ["gmail.msg:<a>"], "msg_keys": ["gmail.msg:<a>"], "rid": "g", "claims": [K]},
               base={"title": "t", "text": "b"}, push=lambda t, b: pushed.append(t) or True, ledger=busy_after_push, claims=u)
    assert u.done_calls == [[K]]
