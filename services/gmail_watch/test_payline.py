# -*- coding: utf-8 -*-
"""Payment / receipt Gmail pushes carry the amount and method: extracted by code from the source and added to the
title + body, ⛔ not left to the model summary. Replays a "PAYMENT RECEIVED" receipt whose push only said "tuition
charged" without 157.00 / Paid via PAD 3695. Expected outputs are the Chinese push text."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from gideon import payline as PL

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("gmail_watch_tp", HERE / "test_watch.py")
TW = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(TW)
W = TW.W

# real mail body excerpt (platform receipt, table flattened one cell per line)
RECEIPT = ("An itemized receipt for this approved payment is attached.\n Effective Sept 1, 2024 , a 2.4% processing fee will be applied"
           " to all credit card transactions.\n Payment Summary\n Fee Date\n Type\n Student\n Activity\n Amount\n GST\n Amount Paid\n"
           " 11/15/2026\n Tuition Fee\n - Nov\n Mia Smith\n Pre-Primary Ballet/Tap Combo (Year 2)* (Sat)\n 149.52\n 7.48\n 157.00\n"
           " Payment:\n 157.00 \n Billing Information\n Paid via PAD 3695\n SUCCESS \n Transaction Date: 11/15/2026 01:29 PM")


def test_real_receipt_amount_and_method():
    # Red if: the date / 2.4% after the "Amount Paid" header is taken as the amount; "Paid via PAD 3695" method not recognized
    f = PL.facts("***PAYMENT RECEIVED***", RECEIPT)
    assert f["amount"] == "157.00" and f["currency"] == "加元" and f["method"] == "PAD 预授权银行扣款 尾号 3695"


def test_card_forms_and_non_payment():
    # Red if: common last-4 formats are not recognized; a list price in marketing mail is taken as a charge (no payment / receipt signal = nothing)
    assert PL.facts("Your receipt", "Total: $45.10 CAD\nVisa ending in 4242")["method"] == "Visa 卡 尾号 4242"
    assert PL.facts("Order confirmation", "You paid US$12.00 with Mastercard ****1234")["currency"] == "美元"
    assert PL.facts("Black Friday sale", "Save $50.00 today only") == {}
    assert PL.facts("Payment received", "Thanks!") == {}                     # no amount = nothing added
    # no total label: ⛔ no guessing (list price / balance / another transaction would be taken as the charge)
    assert PL.facts("Your receipt", "Regular price $120.00, account balance $500.00") == {}
    assert PL.facts("Refund receipt", "Total: $100.00 refunded to Visa ending in 4242") == {}      # refund: ⛔ never reported as a charge
    assert PL.facts("Payment received", "Payment: 157.00\nPaid via PAD 3695\nRefund Policy: no refunds after class starts. 不予退款")["amount"] == "157.00"


def test_render_puts_amount_in_title_and_body():
    # Red if: render ignores the code-extracted payment facts → no amount in title / body (lost whenever the model summary drops it)
    h = {"from_name": "The Example Dance Centre", "from_addr": "noreply@classportal.example", "subject": "***PAYMENT RECEIVED***"}
    s = {"title": "Example Dance 11月学费已扣", "summary": "Mia 周六舞蹈课的11月学费已成功扣款。", "_pay": PL.facts(h["subject"], RECEIPT)}
    title, body = W.render(h, s, "")
    assert "157.00 加元" in title and "尾号 3695" in title
    assert "扣款:157.00 加元,PAD 预授权银行扣款 尾号 3695(从银行账户直接扣,不是信用卡)" in body.splitlines()[2]
    s2 = {**s, "summary": "扣了 157.00 加元,PAD 预授权银行扣款 尾号 3695"}       # the model already wrote everything: no duplicate
    assert W.render(h, s2, "")[1].count("157.00") == 1


def test_handle_one_end_to_end(tmp_path):
    # Red if: handle_one does not compute payment facts before pushing (render unit test green, real push still lacks the amount)
    p = tmp_path / "s.json"
    e = TW.Env({1: TW.msg("<1@x>")}, verdict={"kind": "info", "title": "Example Dance 11月学费已扣", "key": [], "todo": [], "links": []})
    e.run(p)
    e.conn.mails[2] = TW.msg("<2@x>", frm="noreply@classportal.example", subj="***PAYMENT RECEIVED***", text=RECEIPT)
    e.run(p)
    title, body = e.pushes[-1][:2]
    assert "157.00 加元" in title and "PAD 预授权银行扣款 尾号 3695" in body


def test_method_without_tail_and_unknown_method_never_claims_missing():
    # "Paid by Visa" without last 4: the method was missed and the line claimed the mail did not state it.
    # Red if: METHOD_NAME_RE removed (Visa missed) / "not stated" written back when unrecognized / a footer "We accept Visa" taken as the method
    f = PL.facts("Receipt", "Thanks!\nAmount Paid: $12.00\nPaid by Visa\n")
    assert f["method"] == "Visa 卡" and f["line"] == "扣款:12.00 加元,Visa 卡" and "没写" not in f["line"]
    g = PL.facts("Receipt", "Amount Paid: $12.00\nPaid with store credit\nWe accept Visa and Mastercard")
    assert g["method"] == "" and g["line"] == "扣款:12.00 加元" and g["short"] == "12.00 加元"
    assert PL.facts("Receipt", "Amount Paid: $12.00\nPaid via PAD")["line"] == "扣款:12.00 加元,PAD 预授权银行扣款(从银行账户直接扣,不是信用卡)"
