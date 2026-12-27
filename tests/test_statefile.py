# -*- coding: utf-8 -*-
"""Three-way merge of state files + the processing lock (bl-93d89d31): parallel topics don't overwrite each other, and yield while waiting on the model."""
from __future__ import annotations

import json
import threading

from gideon.core import statefile, turnlock


def test_stale_snapshot_only_writes_own_changes(tmp_path):
    # Red if: confirmations added by other topics while the model runs for tens of seconds get overwritten by the old snapshot, or clicked ones come back
    p = tmp_path / "pending.json"
    p.write_text(json.dumps({"t1": {"pid": "a"}, "t3": {"pid": "c"}}))
    mine = statefile.load(p, {})
    other = statefile.load(p, {})
    other["t2"] = {"pid": "b"}
    other.pop("t3")                      # claimed by a card callback meanwhile
    statefile.save(p, other)
    mine.pop("t1")
    mine["t4"] = {"pid": "d"}
    statefile.save(p, mine)
    assert json.loads(p.read_text()) == {"t2": {"pid": "b"}, "t4": {"pid": "d"}}
    mine["t5"] = 1                       # write the same snapshot again: others' additions stay, own deletions don't come back
    statefile.save(p, mine)
    assert json.loads(p.read_text()) == {"t2": {"pid": "b"}, "t4": {"pid": "d"}, "t5": 1}


def test_nested_dicts_and_lists_merge(tmp_path):
    # Red if: two topics append to the same sub-dict / list and the later write overwrites the earlier one
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"jobs": {"a": 1}, "used": [["x"]]}))
    one, two = statefile.load(p, {}), statefile.load(p, {})
    one["jobs"]["b"] = 2
    one["used"].append(["y"])
    two["jobs"]["c"] = 3
    two["used"] = [["z"]]                # removed x, added z
    statefile.save(p, one)
    statefile.save(p, two)
    assert json.loads(p.read_text()) == {"jobs": {"a": 1, "b": 2, "c": 3}, "used": [["y"], ["z"]]}


def test_plain_values_overwrite_and_missing_default_not_shared(tmp_path):
    # Red if: freshly built full data gets merged as a delta; the default object gets mutated
    p = tmp_path / "s.json"
    default: dict = {}
    d = statefile.load(p, default)
    d["a"] = 1
    statefile.save(p, d)
    assert default == {} and json.loads(p.read_text()) == {"a": 1}
    statefile.save(p, {"only": True})
    assert json.loads(p.read_text()) == {"only": True}
    assert statefile.load(tmp_path / "none.json", []) == []
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_writers_lose_nothing(tmp_path):
    # Red if: two threads write the same temp file / read-modify-write isn't mutually exclusive
    p = tmp_path / "s.json"

    def add(n):
        for i in range(30):
            d = statefile.load(p, {})
            d[f"{n}-{i}"] = i
            statefile.save(p, d)
    ts = [threading.Thread(target=add, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert len(json.loads(p.read_text())) == 120


def test_turnlock_released_lets_others_run():
    # Red if: no yield while waiting on the model (a slow question blocks all topics), or a thread without the lock is blocked by released
    ran = threading.Event()

    def other():
        with turnlock.hold():
            ran.set()
    with turnlock.hold():
        t = threading.Thread(target=other)
        t.start()
        assert not ran.wait(0.2)
        with turnlock.released():
            assert not turnlock.held() and ran.wait(5)
            with turnlock.released():      # nested = no-op
                pass
        assert turnlock.held()
    t.join(5)
    with turnlock.released():
        assert not turnlock.held()


def test_revoked_round_may_not_send_or_write_and_pinned_keeps_the_lock():
    # Red if: an abandoned timed-out turn wakes up and still writes; the processing lock is yielded while holding a capability lock (two topics wait on each other)
    seen: list = []
    go, inside = threading.Event(), threading.Event()

    def stuck():
        with turnlock.hold():
            inside.set()
            go.wait(5)
            seen.append(turnlock.dead())
            try:
                turnlock.check()
            except turnlock.Revoked:
                seen.append("refused")
        with turnlock.hold():                   # next turn on the same thread is unaffected
            seen.append(turnlock.dead())
    t = threading.Thread(target=stuck)
    t.start()
    assert inside.wait(5) and turnlock.revoke(t.ident)
    go.set()
    t.join(5)
    assert seen == [True, "refused", False]
    with turnlock.hold():
        with turnlock.pinned(), turnlock.released():
            assert turnlock.held()
        with turnlock.released():
            assert not turnlock.held()


def test_two_versions_of_one_confirm_card_are_never_spliced(tmp_path):
    # Red if: two topics swap the same confirmation card at once, the card shows one version and a click runs both
    path = tmp_path / "pending.json"
    path.write_text(json.dumps({"k": {"pid": "p0", "ts": 1, "items": ["old"]}}))
    a, b = statefile.load(path, {}), statefile.load(path, {})
    a["k"] = {"pid": "p1", "ts": 2, "items": ["mail-v1"]}
    b["k"] = {"pid": "p2", "ts": 3, "items": ["mail-v2"]}
    statefile.save(path, a)
    statefile.save(path, b)
    assert json.loads(path.read_text()) == {"k": {"pid": "p2", "ts": 3, "items": ["mail-v2"]}}


def test_turnlock_revoke_frees_a_stuck_holder():
    # Red if: a stuck thread holds the processing lock and all other topics stall; or it wakes up and releases a lock someone else holds
    stuck_in, unstick, stuck_done = threading.Event(), threading.Event(), threading.Event()

    def stuck():
        with turnlock.hold():
            stuck_in.set()
            unstick.wait(5)
        stuck_done.set()
    t = threading.Thread(target=stuck)
    t.start()
    assert stuck_in.wait(5)
    assert not turnlock.revoke(threading.get_ident()) and not turnlock.revoke(None)
    assert turnlock.revoke(t.ident)
    with turnlock.hold():                       # acquirable at once
        unstick.set()
        assert stuck_done.wait(5)               # the stuck one must ⛔ release mine on exit
        other = threading.Event()

        def third():
            with turnlock.hold():
                other.set()
        t2 = threading.Thread(target=third)
        t2.start()
        assert not other.wait(0.2)
    assert other.wait(5)
    t.join(5)
    t2.join(5)


def test_model_calls_release_the_turnlock():
    # Red if: the model call entry point doesn't yield the processing lock
    import inspect
    from gideon.agents import runner
    from gideon.gateway import llm
    for fn in (runner.run_agent, llm.LocalLLM.chat):
        assert "turnlock.released()" in inspect.getsource(inspect.unwrap(fn))
