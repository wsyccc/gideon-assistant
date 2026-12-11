# -*- coding: utf-8 -*-
"""Payment / receipt mail: code extracts the amount and payment method from the source (design:
docs/design/gmail-payline.md).
Used in two places: gmail-watch pushes (title + body supplement) and the per-mail `payment` field of
`gmail.read_thread` (read by Elsa for follow-up questions).

Motivation: a "PAYMENT RECEIVED" card only said "November tuition charged"; the amount and "Paid via PAD 3695" were
lost (the model summary dropped them and the plain-language rewrite can lose numbers). ⛔ Not left to the prompt:
code extracts by regex from the source and adds them to the title and body; nothing found (not a payment / no
amount) = empty, unchanged.
User-facing output strings (METHOD_ZH, METHOD_NOTE, currency names, the "扣款:" (charged) line) are Chinese by design.
"""
from __future__ import annotations

import re

#: Payment / receipt signal (subject + body); without it nothing is extracted (prices in marketing mail do not count)
SIGNAL_RE = re.compile(
    r"payment\s+(received|confirmation|confirmed|successful|approved|processed)|\breceipt\b|paid\s+(via|by|with|using)|"
    r"amount\s+(paid|charged)|you\s+(paid|were\s+charged)|has\s+been\s+charged|transaction\s+(approved|receipt)|"
    r"已扣款|扣款成功|付款成功|支付成功|收据", re.I)
#: Refund / reversal / return: money is coming back, ⛔ never call it a charge.
#: Only phrases saying "this is a refund" count; clauses like "Refund Policy / no refunds / 不予退款 (non-refundable)" ⛔ do not.
REFUND_RE = re.compile(r"refund\s+(receipt|confirmation|issued|processed|of)|(has\s+been|was|were)\s+refunded|refunded\s+to|"
                       r"\breversal\s+of|credited\s+back|退款(成功|已|到账|金额)|已退款|已退回|冲正", re.I)
_AMT = r"(?:(CAD|USD|C\$|US\$|CA\$|\$)\s*)?(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})(?:\s*(CAD|USD))?"
#: Total labels by priority ("Amount Paid" before generic "Payment / Total"); only whitespace / colon may precede the amount (a header followed by a date does not count)
LABELS = ("amount paid", "total paid", "amount charged", "payment amount", "total charged", "grand total", "you paid",
          "you were charged", "charged", "total", "payment")
#: Payment method + last 4: "Paid via PAD 3695", "Visa ending in 1234", "Mastercard ****1234", "card ending 1234"
METHOD_RES = (
    re.compile(r"paid\s+(?:via|by|with|using)\s+([A-Za-z][A-Za-z .]{0,24}?)\s*(?:ending(?:\s+in)?|x{2,}|\*+|#|-)?\s*(\d{4})\b", re.I),
    re.compile(r"\b(visa|mastercard|master\s*card|amex|american\s+express|interac|debit|discover|pad)\b[^\n\d]{0,20}?"
               r"(?:ending(?:\s+in)?|x{2,}|\*+|#)\s*(\d{4})\b", re.I),
    re.compile(r"\b(card|account)\s+ending(?:\s+in)?\s*[:#]?\s*(\d{4})\b", re.I),
)
#: Method without last 4 ("Paid by Visa"): only a known method name right after paid via/by…; ⛔ a footer "We accept Visa" does not count
METHOD_NAME_RE = re.compile(r"paid\s+(?:via|by|with|using)\s+(?:a\s+|an\s+|your\s+)?"
                            r"(visa|mastercard|master\s*card|amex|american\s+express|interac|debit|discover|pad)\b", re.I)
METHOD_ZH = {"pad": "PAD 预授权银行扣款", "visa": "Visa 卡", "mastercard": "Mastercard 卡", "master card": "Mastercard 卡",
             "amex": "Amex 卡", "american express": "Amex 卡", "interac": "Interac", "debit": "借记卡", "discover": "Discover 卡",
             "card": "卡", "account": "账户"}
#: Extra note for methods the model tends to misdescribe (it once called "PAD 3695" a card)
METHOD_NOTE = {"pad": "(从银行账户直接扣,不是信用卡)"}


def _cur(*tags) -> str:
    return "美元" if any(t and t.upper().startswith("US") for t in tags) else "加元"      # home is in Canada: no currency / "$" means CAD


def amount(text: str) -> tuple[str, str]:
    """→ (amount, currency in plain words); not found = ("", ""). Only an amount right after a total label; ⛔ no
    guessing without a label (list price / balance / another transaction would be taken as the charge) — not found
    means nothing is added and the notification is unchanged."""
    for lab in LABELS:
        m = re.search(rf"\b{lab}\b\s*[::]?\s*{_AMT}", text, re.I)
        if m:
            return m.group(2), _cur(m.group(1), m.group(3))
    return "", ""


def method(text: str) -> str:
    """→ payment method in plain words (e.g. "PAD 预授权银行扣款 尾号 3695" = PAD pre-authorized debit, ending 3695); not found = ""."""
    return _method(text)[0]


def _method(text: str) -> tuple[str, str]:
    """→ (payment method in plain words, extra note)."""
    for rx in METHOD_RES:
        m = rx.search(text)
        if m:
            raw = " ".join(m.group(1).split())
            return f"{METHOD_ZH.get(raw.lower(), raw)} 尾号 {m.group(2)}", METHOD_NOTE.get(raw.lower(), "")
    m = METHOD_NAME_RE.search(text)
    if m:
        raw = " ".join(m.group(1).split()).lower()
        return METHOD_ZH.get(raw, raw), METHOD_NOTE.get(raw, "")
    return "", ""


def facts(subject: str, text: str) -> dict:
    """Payment / receipt → {amount, currency, method, line, short}; not one / no amount = {}."""
    blob = f"{subject or ''}\n{text or ''}"
    if not SIGNAL_RE.search(blob) or REFUND_RE.search(blob):
        return {}
    amt, cur = amount(text or "")
    if not amt:
        return {}
    how, note = _method(text or "")
    return {"amount": amt, "currency": cur, "method": how,
            # unrecognized method: ⛔ never claim "the mail did not say" (it may use wording we miss); amount only
            "line": f"扣款:{amt} {cur}" + (f",{how}{note}" if how else ""),
            "short": f"{amt} {cur}" + (f"({how})" if how else "")}


def apply(title: str, parts: list[str], f: dict) -> str:
    """Add facts to a push: if the body lacks the amount / method, insert a "扣款:…" (charged: ...) line after the from / summary lines;
    if the title lacks the amount, append it. → new title."""
    if not f:
        return title
    if not any(f["amount"] in p for p in parts) or (f["method"] and not any(f["method"] in p for p in parts)):
        parts.insert(min(2, len(parts)), f["line"])
    return title if f["amount"] in title else f"{title} {f['short']}"
