# Deals exit gate: detailed checks and wiring

> Split from `deals-kb.md` (one-page limit; overview / source of truth / fallback there). Checks:
> `src/gideon/deals/gate.py`; wiring: `src/gideon/gateway/agent.py`, `services/feishu_bot/bot.py`. Quoted Chinese
> = family-facing text the gate matches.

## Exit-gate hardening

1. In answers that cite no valid offer number (only expired results / nothing in the store), any line saying "仍可申请 /
   去官网办理 / 恢复上线" (still available / apply on the website / back online) is blocked. If only valid offers are
   cited but results also contain expired ones, an un-numbered line claiming validity is blocked too. Claims about the
   number of valid offers are checked against the latest list and statuses read back by later drill-downs.
   A self-written full count may count all valid items or those listed in the body. Keyword counts only count matches;
   not-yet-started offers are counted separately. Methods-library totals use the receipt's total, not the display
   limit. "黑五那条目前有效" (the Black Friday one is valid), notes on a count that point at one offer, and the
   "要你做什么" (what you need to do) line are checked for validity. Only expired results, none cited -> the answer
   must say they expired / none are valid; a deals question with empty results -> must say nothing is recorded (an
   empty store once let "that offer works, don't worry" through). Non-deals answers with no offer claims are exempt.
2. On "细节" (detail) lines only "source"-type wording may precede a number (no connectives or digits); each numbered
   segment is checked with zero tolerance for claims outside the source text, plus amounts and "go apply" advice on
   expired offers. Contract / sign-up / lock-in and annual-fee terms on offer and detail lines must copy the full
   clause from the same item, with adjacent qualifiers such as "期限两年" / "如果是新户" (two-year term / if a new
   customer). Negation scope across "、"-joined lists is checked as a whole. With multiple items, terms must sit on the
   matching numbered line. Self-written terms are blocked even when the store returned nothing. Verbatim titles,
   bracketed rewards and deadline labels are checked separately. Code answers and in-place drill-down steps pass. If
   the store says "收年费，提供免息分期" (fee charged, interest-free installments), "免年费" (no fee) is rejected.
3. Amounts are compared with units (`gate.money` / `UNITS`): "$" / "刀" (bucks) match CAD / USD, "元" / "块" (yuan)
   also match RMB; CAD ≠ USD, money ≠ points ≠ % ≠ miles. A currency right after a number ("$5k USD") belongs to it,
   never to the next. Store fields are searched separately, never concatenated.
   When checking "go apply" advice, strip titles after numbers, bracketed rewards, fixed phrases and expiry words. The
   drill-down step exemption covers only the full three lines "发生了什么" / "要满足的条件" / "奖励到账" (what happened /
   requirements / bonus posting) after a conclusion with the same offer number, each equal to the code text. "怎么申请:
   可以申请" (how to apply: you can apply), or editing "去官网" into "去官网申请" (apply on the website), is still
   advice. With no valid items, "按上述步骤完成申请" (apply per the steps above) is blocked even without a number. An
   adjacent negation ("请勿按上述步骤操作", don't follow them) is not advice; a double one ("并不是不可以用") is.
   An unverified line must say "看到" (seen), and its nearest date must be seen_day (not today).
   Truncated code answers must keep source amounts intact (never "$1000" -> "$100…").
   "Merchant + reward word" (`[gate] reward_words`, "Amex 新户奖励" new-customer bonus) also counts as a deals
   question; only a category word, or `personal_words` ("我的…账单 / 扣款", my … bill / charge), does not.

## Cashback-portal comparison

If query results carry `portal` (cashback-portal comparison) -> `problem` checks only with `portals.problem` (portals
named, numbers / links only from what was read, the conclusion names the top-ranked one, no other-country portals, no
claim to have activated it on his behalf); fallback = the comparison code answer. `is_deals` / `params_for` recognize
follow-ups in a thread like "amazon.com 呢" (what about amazon.com). See `deals-portals.md`.

## Feishu bot wiring (feishu-bot card)

`turnprompt`'s `Turn.ask` passes `deals_question` to `agent.handle`; `say(deals=…)` uses the deals gate as the `check` of the
plain-language rewrite and the code answer as `fallback`. When Qwen is unavailable, `deals_down` answers by querying the
knowledge base in code (follow-ups read 〔O<number>〕 from the thread); never the tool-less `cloud_answer`.
Both code-query paths pass thread context to `params_for(question, thread)`: "第二个的链接" / "那个怎么申请" (the
second one's link / how to apply for that) drill into the 〔O<number>〕 of the **latest** Gideon answer that cited
numbers (`last_refs`), not the catalog (which would say "not recorded"). If the question names a merchant, or locates a
merchant / category without a reference word ("Amex 新户奖励多少"), query by the question; old thread numbers never
override it. Follow-up (`is_followup`) = a reference word (那个 / 第二个 / ② = that / the second), or only generic
words (链接 / 多少 / 截止 = link / how much / deadline) within `FOLLOWUP_MAX` chars — "学校家长会的报名链接在哪"
(school conference sign-up link) is not (it must not skip the school-source gate).
For non-deals questions where the model happened to call deals.search, the deals gate applies only if the answer talks
about offers (`offer_talk`: cites numbers / offer words / urges applying; "送" (give) in "接送 / 送到学校" (pick-up /
drop-off) does not count), so school times, teacher-message dates, school links or "$20" never get rejected.

## Agent wiring (gateway card)

Deals questions: `handle(deals_question=original question)` -> the reply goes through `deals.gate` (no store query /
number not in store / deadline, link or amount mismatch / expired offer not called expired); rejected `RETRIES` times, then another tier; still failing ->
`direct_fallback` (⛔ a whole card of code answer); `Reply.deals` hands the same checks to the Q&A gate rewrite; no verify-then-answer escalation. See
`deals-kb.md`.
The deals gate is final only when **the question itself is a deals question** (`Ctx.asked`) or the code answer was
substituted. Non-deals question where the model called deals.search -> after the deals gate passes, continue with
verify-then-answer / source priority (`source_guard`) / gap checks. A school answer still failing the deals gate after
one rejection -> source priority's "unsure, checking" (`unsure` escalated by the bot), never the deals code answer.
Here `Reply.deals` carries only the checks with an empty `answer`: the plain-language rewrite and the bot's escalation
draft (`deepanswer`'s `accept`) must pass the deals gate; a failing rewrite falls back to the generic template, never to
the deals code answer (it would answer the wrong question).

Jargon questions (`deals-glossary-flow.md`): if the whole question asks what a word means and at least one word is in
the glossary -> `Ctx.jargon_q`, ahead of the comparison branch; checked only against a jargon result covering them
(`jargon.problem`); not queried -> rejected and told to query; fallback is the jargon code answer (looking up
the table if no query succeeded). If the original question is an offer question, a jargon lookup by the model must not
let it bypass offer checks. Jargon results (qtype = jargon) neither count as an offer-store query nor serve as an offer
fallback; unknown words in the question are checked against the question (never trusting only words the tool looked
up).

Follow-ups (`deals-followup.md`): the fallback gives the item the previous message in the thread explained, ⛔ never the
first item that didn't match the keywords; the method-talk date is written once per answer; the rewritten draft after a
rejection drops the "改动:" (changes) line (apologies carrying a new link or content stay).

Card-opening tasks asking about their own already opened card: rejections are checked against the original question,
only that card may be cited, and the answer must say where to see progress; "有效" (valid) in lists counts only active
ones. See `deals-owncard.md`.

Live-search results go back to the original thread: with view `in_thread` / `other_topic` the answer says "posted in
this thread / in the thread you asked in"; saying DM or naming the wrong place is rejected (`DM_SAY_RE` / `WHERE_BAN`),
see `reply-to-thread.md`.

Continued: `deals-kb-gate-echo.md`
