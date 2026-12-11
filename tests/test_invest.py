# -*- coding: utf-8 -*-
"""Recurring-buy ledger: extraction / normalization / anti-invention / idempotent DB read-back / totals / backfill
reconciliation. DB = a throwaway pgdb PG; model and IMAP are fakes."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from gideon.dev import backlogdb as BD
from gideon.invest import extract as X
from gideon.invest.store import Store, UnknownWrite

CONF = {"invest": {"domains": ["broker.example"]}}
H = {"from_addr": "noreply@broker.example", "from_name": "ExampleBroker", "subject": "Your order was filled",
     "date": "Tue, 3 Nov 2026 09:35:00 -0800", "message_id": "<m1@ws>"}
TEXT = "Your TFSA order to buy XDIV was filled. 10 shares at $31.25 CAD, total $312.50. Executed 2026-11-03 06:35 PT."
TRADE = {"executed_at": "2026-11-03T06:35:00", "account_type": "tfsa", "account_note": "TFSA", "symbol": "xdiv", "side": "buy",
         "quantity": 10, "price": 31.25, "amount": 312.5, "currency": "CAD", "fee": None}


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def fake(res):
    calls = []

    def classify(prompt):
        calls.append(prompt)
        return res
    classify.calls = calls
    return classify


def test_normalize_keeps_true_fields_and_nulls_hallucinated_ones():
    # Red if: invented numbers / symbols from the model are accepted as-is; or account type / currency not normalized
    r = X.normalize(TRADE, TEXT)
    assert (r["symbol"], r["side"], r["account_type"], r["quantity"], r["price"], r["amount"]) == ("XDIV", "buy", "TFSA", 10.0, 31.25, 312.5)
    assert r["flags"] == "tz_assumed_local" and r["executed_at"].startswith("2026-11-03T06:35:00-0")
    bad = X.normalize({**TRADE, "symbol": "QQC", "price": 99.99, "amount": "312.50", "side": "short", "currency": "EUR"}, TEXT)
    assert bad["symbol"] is None and bad["price"] is None and bad["amount"] == 312.5 and bad["side"] is None and bad["currency"] is None
    assert "symbol_not_in_text" in bad["flags"] and "price_not_in_text" in bad["flags"]


def test_extract_unavailable_not_trade_and_empty_shell():
    # Red if: model unavailable is treated as "not a trade" (marked seen, never recorded); non-trades write rows; is_trade without details gets invented values
    body = {"text": TEXT}
    assert X.extract(H, body, classify=fake(None)) is None
    assert X.extract(H, body, classify=fake({"x": 1})) is None
    assert X.extract(H, body, classify=fake({"is_trade": False})) == []
    shell = X.extract(H, body, classify=fake({"is_trade": True, "trades": []}))
    assert len(shell) == 1 and shell[0]["symbol"] is None and shell[0]["flags"] == "extract_empty" and shell[0]["raw_excerpt"].startswith("Your TFSA")
    zw = X.extract(H, {"text": "\u200c \u200c \u200c " + TEXT}, classify=fake({"is_trade": True, "trades": [TRADE]}))
    assert zw[0]["raw_excerpt"] == TEXT                      # Red if: the source excerpt starts with zero-width preview padding (seen in real mail)
    ok = X.extract(H, body, classify=fake({"is_trade": True, "trades": [TRADE]}))
    assert ok[0]["email_date"].startswith("2026-11-03T09:35") and ok[0]["raw_excerpt"] == TEXT


def test_candidate_needs_domain_and_trade_words():
    # Red if: the sender domain is ignored (every mail calls the model) or keywords are ignored (login alerts call the model)
    assert X.is_candidate(H, {"text": ""}, CONF)
    assert not X.is_candidate({**H, "from_addr": "a@evil.com"}, {"text": ""}, CONF)
    assert not X.is_candidate({**H, "subject": "Security alert"}, {"text": "new login"}, CONF)


def test_ingest_idempotent_readback_and_no_second_model_call(store):
    # Red if: reruns write duplicate rows / recorded mail calls the model again / model unavailable is swallowed
    cl = fake({"is_trade": True, "trades": [TRADE]})
    assert X.ingest(H, {"text": TEXT}, CONF, store, classify=cl) == ("recorded", 1)
    assert X.ingest(H, {"text": TEXT}, CONF, store, classify=cl) == ("have", 0)
    assert len(cl.calls) == 1 and len(store.rows()) == 1
    row = store.by_message("<m1@ws>")[0]
    assert row["symbol"] == "XDIV" and row["quantity"] == 10 and row["fee"] is None and row["account_type"] == "TFSA"
    h2 = {**H, "message_id": "<m2@ws>"}
    assert X.ingest(h2, {"text": TEXT}, CONF, store, classify=fake(None)) == ("retry", 0)
    assert not store.has("<m2@ws>")
    assert X.ingest(h2, {"text": TEXT}, CONF, store, classify=fake({"is_trade": False})) == ("not_trade", 0)


def test_record_unknown_when_readback_short(store, monkeypatch):
    # Red if: a wrong read-back row count after writing still counts as success
    monkeypatch.setattr(Store, "by_message", lambda self, m: [])
    with pytest.raises(UnknownWrite):
        store.record("<x>", [{"symbol": "XDIV"}])


def test_summary_by_month_and_symbol_and_currency(store):
    # Red if: totals do not split by currency / month, sells are not subtracted, or empty shell rows are summed
    def row(mid, day, sym, side, amt, cur="CAD"):
        store.record(mid, [{"executed_at": f"2026-{day}T10:00:00-08:00", "symbol": sym, "side": side, "amount": amt, "currency": cur}])
    row("a", "10-20", "XDIV", "buy", 300)
    row("b", "11-03", "XDIV", "buy", 312.5)
    row("c", "11-03", "QQC", "buy", 100)
    row("d", "11-10", "QQC", "sell", 40)
    row("e", "11-10", "VFV", "buy", 50, "USD")
    store.record("f", [{"flags": "extract_empty"}])
    by_m = {(r["key"], r["currency"]): r for r in store.summary()}
    assert by_m[("2026-11", "CAD")]["buy_amount"] == 412.5 and by_m[("2026-11", "CAD")]["net_invested"] == 372.5
    assert by_m[("2026-11", "USD")]["buy_amount"] == 50 and by_m[("2026-10", "CAD")]["trades"] == 1
    by_s = {r["key"]: r for r in store.summary(month="2026-11", group="symbol")}
    assert by_s["QQC"]["net_invested"] == 60 and by_s["XDIV"]["buy_amount"] == 312.5
    assert [r["trades"] for r in store.summary(symbol="xdiv")] == [1, 1]


def test_invest_trades_capability_reads_store(store):
    # Red if: the capability does not filter by month / symbol, or bad args are not rejected before the side effect
    from types import SimpleNamespace
    from gideon.connectors import invest as C
    from gideon.core.executor import BeforeEffectError
    store.record("a", [{"executed_at": "2026-11-03T10:00:00-08:00", "symbol": "XDIV", "side": "buy", "amount": 10, "currency": "CAD"}])
    ctx = SimpleNamespace(invest_store=store)
    assert C.trades({"month": "2026-11"}, ctx)["summary"][0]["buy_amount"] == 10
    assert C.trades({"group": "detail", "symbol": "xdiv"}, ctx)["count"] == 1
    with pytest.raises(BeforeEffectError):
        C.trades({"month": "11"}, ctx)


def _backfill_mod():
    spec = importlib.util.spec_from_file_location("invest_backfill", Path(__file__).parents[1] / "services/gmail_watch/invest_backfill.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["invest_backfill"] = m
    spec.loader.exec_module(m)
    return m


def test_backfill_counts_match_and_rerun_adds_nothing(store):
    # Red if: backfill writes duplicates / does not dedup by message_id / reconciliation counts disagree (after backfill they must match the confirmation mails)
    B = _backfill_mod()
    mails = {}
    for i in range(1, 8):
        mails[i] = (f"From: WS <noreply@broker.example>\r\nSubject: Order filled\r\nDate: Tue, 3 Nov 2026 09:3{i}:00 -0800\r\n"
                    f"Message-ID: <t{i}@ws>\r\n\r\n").encode() + TEXT.encode()
    mails[8] = b"From: WS <noreply@broker.example>\r\nSubject: Security alert\r\nMessage-ID: <s@ws>\r\n\r\nnew login"
    mails[9] = mails[1]                                     # duplicate delivery with the same message_id

    class Conn:
        def select(self, box, readonly=False):
            assert readonly
            return "OK", [b"1"]

        def response(self, k):
            return "OK", [b"1"]

        def uid(self, cmd, *a):
            assert cmd in ("SEARCH", "FETCH")
            if cmd == "SEARCH":
                return "OK", [" ".join(map(str, mails)).encode()]
            raw = mails[int(a[0])]
            if "HEADER" in a[1]:
                raw = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            return "OK", [(b"x", raw), b")"]

    cl = fake({"is_trade": True, "trades": [TRADE]})
    st = B.backfill(Conn(), CONF, store, classify=cl)
    assert (st["scanned"], st["candidates"], st["recorded_mails"], st["failed"]) == (8, 7, 7, 0) and len(store.rows()) == 7
    st2 = B.backfill(Conn(), CONF, store, classify=cl)
    assert st2["already"] == 7 and st2["rows_written"] == 0 and len(store.rows()) == 7 and len(cl.calls) == 7


def test_numbers_only_count_in_the_part_the_model_saw():
    # Red if: with mail read up to 12000 chars, the model only sees the first BODY_CHARS but the amount check searches the full text —
    # a number that happens to be in the footer (99.99) vouches for an invented price in the ledger
    body = {"text": TEXT + " " + "x" * X.BODY_CHARS + " Promo price 99.99"}
    rows = X.extract(H, body, classify=fake({"is_trade": True, "trades": [{**TRADE, "price": 99.99}]}))
    assert rows[0]["price"] is None and "price_not_in_text" in rows[0]["flags"] and rows[0]["amount"] == 312.5


def test_number_cut_at_body_limit_is_not_evidence():
    # Red if: the body is cut in the middle of $123.45 as $12, the model copies 12 and the check also finds 12 in the cut text,
    # recording a fee that is not in the source
    body = {"text": TEXT + " " + "y" * (X.BODY_CHARS - len(TEXT) - 5) + " $123.45 more"}
    assert body["text"][:X.BODY_CHARS].endswith("$12") and X.visible(body["text"]).endswith("y")
    rows = X.extract(H, body, classify=fake({"is_trade": True, "trades": [{**TRADE, "fee": 12}]}))
    assert rows[0]["fee"] is None and "fee_not_in_text" in rows[0]["flags"]
    assert "$12" not in X.build_prompt(H, body) and X.visible(TEXT) == TEXT


def test_visible_without_any_whitespace_drops_trailing_number_fragment():
    # Red if: with no whitespace in the first BODY_CHARS chars the cut cannot back off, so the truncated $12 still enters the prompt and the evidence
    text = "x" * (X.BODY_CHARS - 3) + "$123.45"
    assert text[:X.BODY_CHARS].endswith("$12") and not X.visible(text).endswith("12") and X.visible(text).endswith("x")
