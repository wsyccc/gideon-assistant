+++
id = "payline"
title = "Payment / receipt facts (amount + payment method)"
summary = "For payment / receipt mail, code extracts the amount and payment method from the source, used by gmail-watch push titles / bodies and by the per-mail payment field of gmail.read_thread."
expert = "gideon-dev"
paths = ["src/gideon/payline.py"]
design = ["docs/design/gmail-payline.md"]
tests = ["services/gmail_watch/test_payline.py", "tests/test_gmail_thread.py"]
+++
- Only payment / receipt signals + an amount after a total label count; no label → ⛔ no guessing; refunds / reversals excluded (policy clauses do not count).
- PAD adds "direct bank-account debit, not a credit card" (the model once called it a card).
