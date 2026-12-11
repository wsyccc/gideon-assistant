# -*- coding: utf-8 -*-
"""PayPower prepaid-card routine muting: debit 1000 / credit 500 are not pushed, any other PayPower mail is; decided by code, no model."""
from __future__ import annotations

from datetime import datetime

import pytest

from services.gmail_watch import paypower as PP
from services.gmail_watch.test_watch import CONF, TODAY, Env, W, msg

PPC = {"domains": ["paypower.ca"], "routine": ["debit:1000.00", "credit:500.00"]}
FROM = "no-reply@paypower.ca"
SUBJ = "Cardholder Alert / Alerte pour le titulaire de la carte"


def alert(direction: str, amt: str, balance: str = "2,087.06", desc: str = "Bill Payment", line_amt: str | None = None) -> str:
    """Body structure of real alert mail; card digits and names replaced."""
    la = amt if line_amt is None else line_amt
    if direction == "debit":
        head = (f"The following debit transaction has been charged to your PayPower Prepaid Mastercard® ending in *0000 is CAD {amt}. \n"
                f" Le montant de l’opération de débit suivante a été facturé sur votre Carte Prépayée MastercardMD PayPower se terminant par *0000 est de CAD {amt}. \n")
    else:
        head = (f"The following credit transaction on your PayPower Prepaid Mastercard ® ending in *0000 is CAD {amt}. \n"
                f" Le montant de l’opération de crédit suivante sur votre Carte Prépayée Mastercard MD PayPower se terminant par *0000 est de CAD {amt}. \n")
    return ("(https://paypower.ca/) \n Hello / Bonjour NAME \n " + head +
            f" Transaction Amount / Montant de l’opération CAD {la} \n"
            f" Transaction Description / Description de l’opération {desc} \n"
            " Transaction Date and Time / Date et heure de l’opération 11-12-2026 03:45 PM (GMT) \n"
            f" Current Balance / Solde actuel CAD {balance} \n Merchant / Commerçant CAN \n"
            " If you have any questions, please call customer service at 1-888-677-3299.")


# ---- rules (pure functions)
@pytest.mark.parametrize("direction,amt", [("debit", "-1,000.00"), ("credit", "500.00"), ("debit", "-1000"), ("credit", "500"),
                                           ("credit", "500.0"), ("debit", "- 1,000.00")])
def test_routine_amounts_muted(direction, amt):
    # Red if: any of $1,000.00 / no thousands separator / no decimals / one decimal / spaced minus is missed → routine transactions disturb Alex
    assert PP.routine_hit("paypower.ca", alert(direction, amt), PPC)


@pytest.mark.parametrize("direction,amt", [
    ("debit", "-999.00"), ("debit", "-1,001.00"), ("debit", "-1,000.01"), ("debit", "-999.99"), ("debit", "-1.95"),   # other debit amounts (incl. the fee)
    ("credit", "1,000.00"), ("debit", "-500.00"),                       # wrong direction: credit 1000 / debit 500
    ("credit", "499.99"), ("credit", "500.01"), ("credit", "5,000.00"), ("debit", "-10,000.00"), ("credit", "104.21"),
])
def test_other_amounts_or_directions_pushed(direction, amt):
    # Red if: approximate amounts / direction ignored / only leading digits compared → unusual transactions muted
    assert PP.routine_hit("paypower.ca", alert(direction, amt), PPC) == ""


def test_real_footer_do_not_reply_does_not_block_mute():
    # Red if: negation words are searched in the whole body → the real footer "Please do not reply" makes every routine mail push
    t = alert("debit", "-1,000.00") + "\n Please do not reply to this system-generated email delivery."
    assert PP.routine_hit("paypower.ca", t, PPC)


def test_balance_never_taken_as_amount():
    # Red if: the Current Balance line (1,000.00 / 500.00) is taken as the amount → a 1.95 debit is muted as routine
    assert PP.routine_hit("paypower.ca", alert("debit", "-1.95", balance="1,000.00"), PPC) == ""
    assert PP.routine_hit("paypower.ca", alert("credit", "20.00", balance="500.00"), PPC) == ""


@pytest.mark.parametrize("text", [
    alert("debit", "-1,000.00", line_amt="-1.95"),                     # sentence and amount line disagree
    alert("debit", "1,000.00"),                                         # debit but positive
    alert("credit", "-500.00"),                                         # credit but negative
    alert("debit", "-1,000.00") + "\n The following credit transaction on your card is CAD 500.00.",   # two transactions in one mail
    alert("debit", "-1,000.00") + "\n The following reversal transaction was posted.",                  # another transaction of a different type
    alert("debit", "-1,000.00") + "\n Transaction Amount / Montant de l’opération USD 20",               # unrecognized second amount line
    alert("debit", "-1,000.00").replace("Transaction Amount / Montant de l’opération", "Montant"),     # no amount line
    "Hello / Bonjour NAME The status of your PayPower Prepaid Mastercard ® ending in *0000 has recently changed.",   # card status change
    "Bill Submitted Hello! PayPower has successfully submitted the following bill *BRIM FINANCIAL( Brim ) $1000.00 CAD*",  # old template
    "Reload Successful Hello! Your card ending in 0000 has been reloaded with *$500.00 CAD*",
    alert("debit", "-1,000.005"),
    alert("debit", "-1,000.00").replace("has been charged", "has not been charged"),             # negated sentence (off-template)
    alert("debit", "-1,000.00").replace("has been charged", "was reversed and has been charged"),
    alert("debit", "-1,000.00").replace("has been charged to", "was attempted on"),               # off-template (rejected even without a negation word)
    alert("debit", "-1,000.00", desc="Bill Payment Reversal"),                                  # description is a reversal / refund / hold
    alert("credit", "500.00", desc="Refund"),
    alert("debit", "-1,000.00", desc="Pending Bill Payment"),
    alert("credit", "5,00"), alert("debit", "-1,000,00"),                                         # French decimal comma: must not read as 500 / 100000
    alert("credit", "1" * 40 + ".00"),                                                          # very long number: no crash, pushed (risk of being cut to 1,000.00)
    "",
])
def test_unparseable_or_inconsistent_pushed(text):
    # Red if: a guessed amount when uncertain → anomalous mail (amount mismatch / several transactions / new template) swallowed
    assert PP.routine_hit("paypower.ca", text, PPC) == ""


def test_only_paypower_domain_and_config_driven():
    # Red if: another sender with the same format is muted; or routine is hard-coded so config changes have no effect
    assert PP.routine_hit("evil.com", alert("debit", "-1,000.00"), PPC) == ""
    assert PP.routine_hit("paypower.ca.evil.com", alert("debit", "-1,000.00"), PPC) == ""
    assert PP.routine_hit("mail.paypower.ca", alert("debit", "-1,000.00"), PPC)
    assert PP.routine_hit("paypower.ca", alert("debit", "-1,000.00"), {**PPC, "routine": ["credit:500"]}) == ""
    assert PP.routine_hit("paypower.ca", alert("debit", "-1,000.00"), {}) == ""


def test_real_config_has_paypower_routine():
    # Red if: the production config lacks [paypower] or has wrong amounts / directions
    pp = W.load_conf()["paypower"]
    assert "paypower.ca" in pp["domains"]
    assert {(d, str(a)) for d, a in PP.routine_set(pp)} == {("debit", "1000.00"), ("credit", "500.00")}


# ---- wired into handle_one / run
CONFP = {**CONF, "paypower": PPC, "preference_exceptions": {"keywords": ["failed", "declined"]}}


def runp(e, p):
    return W.run(now=datetime(2026, 11, 5, 10, 0, tzinfo=W.TZ), connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push,
                 alert_push=e.alert_push, cal_write=e.cal_write, state_path=p, today=TODAY, conf=CONFP)


def test_replay_11_12_batch_routine_muted_fee_pushed(tmp_path):
    # real batch: 6 credit-500 + 1 debit-1000 muted, no model, recorded in seen; the 1.95 fee is pushed
    # Red if: handle_one does not use the paypower rule (all 8 pushed), or muted mail is not recorded in seen (retried next run)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    runp(e, p)
    batch = [alert("credit", "500.00", balance=f"{3089.01 - i * 500:,.2f}", desc="Black Hawk POS Load") for i in range(6)]
    batch += [alert("debit", "-1,000.00"), alert("debit", "-1.95", desc="Bill Payment Fee")]
    for i, t in enumerate(batch, start=2):
        e.conn.mails[i] = msg(f"<{i}@pp>", frm=FROM, subj=SUBJ, text=t)
    for _ in range(3):                                               # max_per_run default 6
        runp(e, p)
    assert len(e.pushes) == 1 and len(e.prompts) == 1
    seen = W.load_state(p)["seen"]
    assert all(f"<{i}@pp>" in seen for i in range(2, 10))


def test_exception_keyword_overrides_routine(tmp_path):
    # Red if: a matching amount mutes without checking failed / declined → a failed debit is swallowed
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    runp(e, p)
    e.conn.mails[2] = msg("<2@pp>", frm=FROM, subj=SUBJ, text=alert("debit", "-1,000.00", desc="Bill Payment declined"))
    runp(e, p)
    assert len(e.pushes) == 1


@pytest.mark.parametrize("verdict", [{"verdict": "quiet", "reason": "例行"}, {"kind": "ad"}])
def test_non_routine_paypower_never_swallowed_by_model(tmp_path, verdict):
    # Red if: a non-routine PayPower mail (1.95 fee) judged quiet / ad by the model is not pushed, violating "everything else is pushed"
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict=verdict)
    conf = {**CONFP, "preference": [{"text": "ExampleBroker 定投成交确认不用推"}]}
    W.run(now=datetime(2026, 11, 5, 10, 0, tzinfo=W.TZ), connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push,
          alert_push=e.alert_push, cal_write=e.cal_write, state_path=p, today=TODAY, conf=conf)
    e.conn.mails[2] = msg("<2@pp>", frm=FROM, subj=SUBJ, text=alert("debit", "-1.95"))
    W.run(now=datetime(2026, 11, 5, 10, 0, tzinfo=W.TZ), connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push,
          alert_push=e.alert_push, cal_write=e.cal_write, state_path=p, today=TODAY, conf=conf)
    assert len(e.pushes) == 1


def test_truncated_body_not_muted(tmp_path):
    # Red if: with the body cut at BODY_CHARS (the rest may hold a failure notice / another transaction), it is still muted from the first part
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    runp(e, p)
    e.conn.mails[2] = msg("<2@pp>", frm=FROM, subj=SUBJ, text=alert("debit", "-1,000.00") + " " + "x" * W.BODY_CHARS)
    runp(e, p)
    assert len(e.pushes) == 1
