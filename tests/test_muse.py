# -*- coding: utf-8 -*-
"""muse.owner_confirm / idle.record_sale. The DB is the throwaway PG from tests/pgtmp.py; card sending is fake, no network.
Item names and summaries are Chinese test data (owner-facing card text)."""
from __future__ import annotations

import pytest

from gideon.connectors import muse
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.dev import backlogdb as BD
from gideon.idle.store import Store
from tests.test_connectors import Ctx


@pytest.fixture
def ctx(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    x = Ctx(run=None)
    object.__setattr__(x, "idle_store", Store(c.pg("gideon_rw", name))) if False else None
    x.idle_store = Store(c.pg("gideon_rw", name))
    return x


def _listed(ctx):
    it = ctx.idle_store.add(name="耳机")
    for to in ("researched", "drafted", "approved", "listed"):
        it = ctx.idle_store.transition(it["id"], to)
    return it


def test_record_sale_asks_alex_instead_of_marking_sold(ctx, monkeypatch):
    # Fails if: record_sale sets sold directly -> Muse marks items sold bypassing the owner (acceptance: marking sold asks the owner first)
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    sent = []
    monkeypatch.setattr(muse, "_send", lambda card, key: sent.append((card, key)) or "om_1")
    fresh = ctx.idle_store.add(name="没上架的")
    with pytest.raises(BeforeEffectError):
        muse.record_sale({"item_id": fresh["id"], "price_cad": "10"}, ctx)
    it = _listed(ctx)
    r = muse.record_sale({"item_id": it["id"], "price_cad": "45.5", "buyer": "Sam"}, ctx)
    assert r["queued"] and muse.verify_sale({}, r, ctx)[0]
    assert ctx.idle_store.get(it["id"])["status"] == "listed"
    assert "ask_yes" in str(sent[0][0]) and "45.5" in str(sent[0][0])


@pytest.mark.parametrize("p", [{"item_id": "nope", "price_cad": "5"}, {"item_id": "x", "price_cad": "abc"}])
def test_record_sale_bad_input_is_before_effect(ctx, p, monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    with pytest.raises(BeforeEffectError):
        muse.record_sale(p, ctx)


def test_owner_confirm_sends_card_with_idempotent_key(ctx, monkeypatch):
    # Fails if: an identical replay creates another request / sends another card; distinct matters are swallowed as duplicates
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    it = ctx.idle_store.add(name="耳机")
    sent = []
    monkeypatch.setattr(muse, "_send", lambda card, key: sent.append((card, key)) or f"om_{len(sent)}")
    r = muse.owner_confirm({"item_id": it["id"], "summary": "买家想周六取", "kind": "meetup"}, ctx)
    r2 = muse.owner_confirm({"item_id": it["id"], "summary": "买家想周六取", "kind": "meetup"}, ctx)
    r3 = muse.owner_confirm({"item_id": it["id"], "summary": "买家想周日取", "kind": "meetup"}, ctx)
    assert r["ok"] and r["ask_id"] == r2["ask_id"] != r3["ask_id"] and len(sent) == 2
    assert "买家想周六取" in str(sent[0][0]) and "ask_yes" in str(sent[0][0])
    assert muse.verify_owner({}, r, ctx)[0]


def test_owner_confirm_below_floor_is_declined_without_leaking_floor(ctx, monkeypatch):
    # Fails if: below-floor offers are still pending / the return value contains the floor number (returned to Muse via MCP)
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    it = ctx.idle_store.add(name="耳机", floor_cad=150)
    monkeypatch.setattr(muse, "_send", lambda card, key: "om_1")
    r = muse.owner_confirm({"item_id": it["id"], "summary": "offer 100", "kind": "concession", "amount_cad": "100"}, ctx)
    assert r["decision"] == "declined" and "150" not in str(r)
    with pytest.raises(BeforeEffectError):         # counter-offer without an amount
        muse.owner_confirm({"item_id": it["id"], "summary": "offer", "kind": "concession"}, ctx)


def test_owner_confirm_guards(ctx, monkeypatch):
    it = ctx.idle_store.add(name="耳机")
    monkeypatch.setattr(muse, "_send", lambda card, key: pytest.fail("should not send"))
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    with pytest.raises(BeforeEffectError):
        muse.owner_confirm({"item_id": "nope", "summary": "x"}, ctx)
    with pytest.raises(BeforeEffectError):
        muse.owner_confirm({"item_id": it["id"], "summary": "  "}, ctx)
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "s1")       # dev sessions default to dry-run so the owner isn't disturbed
    with pytest.raises(BeforeEffectError, match="dry-run"):
        muse.owner_confirm({"item_id": it["id"], "summary": "x"}, ctx)


def test_owner_confirm_no_message_id_is_unknown(ctx, monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    it = ctx.idle_store.add(name="耳机")
    monkeypatch.setattr(muse, "_send", lambda card, key: "")
    with pytest.raises(RemoteOutcomeUnknown):
        muse.owner_confirm({"item_id": it["id"], "summary": "x"}, ctx)
