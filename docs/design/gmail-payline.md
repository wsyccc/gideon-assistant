# Gmail payments / receipts: amount and payment method

> Split out of `gmail-watch.md` (one-page 8 KB limit).

Motivation: a "PAYMENT RECEIVED" push only said "November tuition charged"; the amount (157.00) and "Paid via PAD
3695" were lost (the model summary dropped them, and the plain-language rewrite can lose numbers too).

`gideon.payline.facts(subject, body)` extracts only when there is a payment / receipt signal (payment received /
receipt / paid via / amount paid / 已扣款 "charged" …) and it is not a refund / reversal (only phrases about this payment like
"refund receipt / has been refunded / 已退款 (refunded)" count; "Refund Policy" / "non-refundable" clauses do not).
- Amount: only from total labels (Amount Paid → … → You paid / Charged → Total → Payment); only whitespace / a colon
  may sit between label and amount (a table header followed by a date does not count). No label → ⛔ no guessing
  (list price / balance would be taken as the charge). No currency or "$" = CAD; US$ / USD = USD.
- Method: "Paid via PAD 3695", "Visa ending in 4242", "Mastercard ****1234", "card ending 1234". Method without a
  last-4 ("Paid by Visa") → "Visa card" (only a known method name right after paid via/by/with/using; a footer like
  "We accept Visa" does not count). Unrecognized method → amount only; ⛔ never claim "the mail did not state the
  method" (it may use wording we do not recognize).

`payline.apply` in `render`: if the title lacks the amount, append e.g. "157.00 CAD (PAD pre-authorized debit, last 4
3695)" in Chinese (the title is not rewritten, so it is always visible); if the body is incomplete, insert one
"payment: …" line. Nothing extracted = unchanged. `gmail.read_thread` attaches `payment` to each payment mail (same
function, on the full text before truncation) so Elsa can answer follow-ups directly; ⛔ never call a PAD
pre-authorized bank debit a "card". Tests: `test_payline.py`, `tests/test_gmail_thread.py`.
