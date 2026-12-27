# Deals exit gate, continued: numbers from the question, operations in methods, escalation and template drafts

Continues `deals-kb-gate.md` (page limit).

## Numbers from his question

An amount / points figure not in the KB source and only in the question counts only as "repeating his words": denying or questioning it, referring to his own order or the money he plans to add,
or comparing with a source figure in the same sentence. Placed as a reward / threshold / limit (「奖励是 $500」「要刷 $5,000」 "the reward is / you need to spend") without negation = stated as fact, rejected.
Lines without an id are judged the same way (no source to compare).

## Operations in method lines

Methods are forum / group claims, not compared verbatim; but transfer / companion / selling / proxy / closing a card / cashing out / chargeback dispute / name change
⛔ can't be written as a step unless the entry's text (steps included) has them (not merely discouraging them) (`gate.OPERATION_RES`). Discouraging them, or saying the source doesn't mention them, passes.

Full-width punctuation in regexes is always written as escapes like `\uff0c`; regression tests run full-width and half-width.

## Escalation and template drafts

- The escalation tier checks only assertions; when the exit checks the whole adopted text, verbatim 「依据:…」 (evidence) lines aren't treated as offers outside the KB (`gate.check_without_quotes`,
  exempting only those lines present in the adopted draft).
- When all rewrites fail and the code template is used, **what is actually sent** also passes `deals.check`; if it only fails after adding links → send without links; if both fail →
  check whether the KB code answer passes as is (send it if so); else say honestly 「这次没整理出核得过的回答」 (no verifiable answer this time; `plainout.unverified`,
  passed only for deals answers, other exits unchanged). If the original text is itself a code answer it is sent as is, ⛔ not replaced by this.
