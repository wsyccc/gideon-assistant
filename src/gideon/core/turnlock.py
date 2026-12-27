# -*- coding: utf-8 -*-
"""Turn lock: a message-queue worker holds it for the whole job, yielding only while **waiting on a model / read-only tool**.

The bot's state handling relied on a single thread for no interleaving; with parallelism the slow part is the tens of seconds in the model, so yielding
there is enough, and the rest still runs one thread at a time. For threads without the lock (other processes, card callbacks, scheduled jobs) `released()` is a no-op.
Writes holding a capability mutex pin with `pinned()` and do not yield meanwhile (never let two topics wait on each other's lock).
When a stuck thread keeps the lock, the timeout handler takes it back with `revoke(thread id)` (otherwise every topic stops); once it wakes `dead()` is true
and write capabilities and message sends are all refused.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

_cv = threading.Condition()
_owner: int | None = None
_revoked: set[int] = set()
_local = threading.local()


class Revoked(RuntimeError):
    """This turn was abandoned after timing out: never send messages or write anything more."""


def dead() -> bool:
    return threading.get_ident() in _revoked


def check() -> None:
    if dead():
        raise Revoked("this turn was abandoned after timing out")


def held() -> bool:
    return getattr(_local, "held", False)


def _acquire() -> None:
    global _owner
    with _cv:
        while _owner is not None:
            _cv.wait()
        _owner = threading.get_ident()
    _local.held = True


def _release() -> None:
    global _owner
    _local.held = False
    with _cv:
        if _owner == threading.get_ident():       # was revoked → someone else may hold it now, never release it for them
            _owner = None
            _cv.notify()


def revoke(ident: int | None) -> bool:
    """Declare this thread's turn void and take the lock back if it holds it (it is stuck). → whether it did hold it."""
    global _owner
    with _cv:
        if ident is None:
            return False
        _revoked.add(ident)
        if _owner != ident:
            return False
        _owner = None
        _cv.notify()
        return True


@contextmanager
def hold():
    if held():
        yield
        return
    _revoked.discard(threading.get_ident())       # new turn (thread ids get reused)
    _acquire()
    try:
        yield
    finally:
        if held():
            _release()
        _revoked.discard(threading.get_ident())


@contextmanager
def pinned():
    """`released()` has no effect inside this block."""
    _local.pins = getattr(_local, "pins", 0) + 1
    try:
        yield
    finally:
        _local.pins -= 1


@contextmanager
def released():
    if not held() or getattr(_local, "pins", 0):
        yield
        return
    _release()
    try:
        yield
    finally:
        _acquire()
