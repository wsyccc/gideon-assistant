"""Mute PayPower prepaid-card routine transactions: "debit $1,000" and "credit $500" are Alex's normal top-up /
payment and are not pushed; any other PayPower mail (other amounts, other types, unrecognized formats) is pushed.
Pure code, no model.

Rules (all must hold to mute; any failure = push):
① sender domain in [paypower].domains;
② the body has exactly one English transaction sentence "The following debit|credit transaction … is CAD <amount>";
③ exactly one "Transaction Amount … CAD <amount>" line, equal to the sentence amount (⛔ never the Current Balance line);
④ direction matches sign: debit negative, credit positive;
⑤ (direction, absolute amount) is in [paypower].routine (default debit 1000.00 / credit 500.00, exact to the cent).
Exception keywords (failed / declined …) are checked first by the caller; a hit always pushes."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_NUM = r"-?\s*(?:\d{1,3}(?:,\d{3})+|\d{1,9})(?:\.\d{1,2})?"      # thousands groups must be 3 digits ("5,00" French decimals rejected), at most 9 integer digits
_AMT = r"CAD\s*(" + _NUM + r")(?![\d,.]*\d)"
_CARD = r"your PayPower Prepaid Mastercard\s*®?\s*ending in \*\d{4}"
SENTENCE = re.compile(r"The following\s+(?:(debit)\s+transaction has been charged to|(credit)\s+transaction on)\s+" + _CARD + r"\s+is\s+" + _AMT, re.I)
AMOUNT_LINE = re.compile(r"Transaction Amount\b[^\n]{0,80}?" + _AMT, re.I)
_ANY_TXN = re.compile(r"The following\s+\w+\s+transaction", re.I)
_ANY_TXN_LINE = re.compile(r"The following\s+\w+\s+transaction[^\n]*", re.I)
_ANY_AMOUNT = re.compile(r"Transaction Amount", re.I)
ODD = re.compile(r"\bnot\b|revers|cancel|refund|pending|declin|dispute|fraud|hold\b", re.I)   # negation / reversal / dispute words in the sentence or description: not routine
DESC = re.compile(r"Transaction Description\b[^\n]*", re.I)                # (only these two places: the footer always has "Please do not reply")
CENT = Decimal("0.01")


def _dec(s: str) -> Decimal | None:
    try:
        return Decimal(re.sub(r"[\s,]", "", s))
    except InvalidOperation:
        return None


def parse(text: str) -> tuple[str, Decimal] | None:
    """→ (debit|credit, signed amount); uncertain (none / several / amounts disagree / sign contradicts direction) → None."""
    if len(_ANY_TXN.findall(text)) != 1:
        return None
    sm, am = SENTENCE.findall(text), AMOUNT_LINE.findall(text)
    if len(sm) != 1 or len(am) != 1 or len(_ANY_AMOUNT.findall(text)) != 1:   # an unrecognized second amount line also counts as multiple transactions
        return None
    if ODD.search(_ANY_TXN_LINE.search(text).group(0)) or any(ODD.search(d) for d in DESC.findall(text)):
        return None
    direction, raw = (sm[0][0] or sm[0][1]).lower(), sm[0][2]
    a, b = _dec(raw), _dec(am[0])
    if a is None or b is None or a != b or a == 0:
        return None
    if (direction == "debit") != (a < 0):
        return None
    return direction, a


def routine_set(conf: dict) -> set[tuple[str, Decimal]]:
    out = set()
    for r in conf.get("routine", []):
        d, _, amt = str(r).partition(":")
        v = _dec(amt)
        if d.strip().lower() in ("debit", "credit") and v is not None:
            out.add((d.strip().lower(), abs(v).quantize(CENT)))
    return out


def is_sender(from_domain: str, conf: dict) -> bool:
    """Sender domain is PayPower's (equal or a subdomain)."""
    doms = [str(d).lower() for d in conf.get("domains", [])]
    return any(from_domain == d or from_domain.endswith("." + d) for d in doms)


def routine_hit(from_domain: str, text: str, conf: dict) -> str:
    """Routine transaction → a note (e.g. "debit CAD 1000.00"), else ''. conf = the [paypower] table of gmail_watch.toml."""
    if not is_sender(from_domain, conf):
        return ""
    p = parse(text)
    if p is None:
        return ""
    direction, amt = p
    try:
        key = (direction, abs(amt).quantize(CENT))
    except InvalidOperation:
        return ""
    if key not in routine_set(conf):
        return ""
    return f"{direction} CAD {key[1]}"
