# Deals: scrubbing outbound questions

> Feature card `docs/features/deals-kb.md`; code `src/gideon/deals/live.py` (`cut` / `_scrub` / `_drop_grouped` and the
> comments on its header constants), `src/gideon/connectors/deals.py` (`deals.search` applies `live.cut` to incoming
> questions); tests `tests/test_deals_live.py` (`test_grouped_*` / `test_truncation_*` / `test_cut_keeps_*`). Live
> search itself: `deals-live.md`.

## Where it applies

The owner's question leaves the house in two places: web-search query terms / forum tags (`live._tokens` ->
`web_query` / `terms`), and the question given to cloud models (`services/deals_kb/live.py::model_question`, which goes
into Codex / Claude prompts via the runner). Both go through `live._scrub` first; family names are removed separately
(`model_question` replaces them with "家人", family member). The bug this fixes: recognizing only runs of 4+ digits let SIN-style
3-3-3 numbers, the first two groups of "(416) 555-1234", and full-width digits pass into model prompts unchanged.

## Truncation (`live.cut`, to 200 chars)

- Not over length -> returned unchanged. When truncated: a cut mid-word drops the partial word (first half of an email /
  link / account; "jdoe@例" (a truncated "jdoe@example") left by truncation goes with its username); a cut on a word boundary never drops a whole
  word. Then the preceding digit groups ("123 456 789" cut to "123 45" has only 5 digits and step 2 below would miss
  it) and adjacent account characters are removed.
- Truncation happens in exactly one place: the `deals.search` connector and the stored question (`new_record`) both use
  `live.cut`. Never a separate `[:200]` — live would receive exactly 200 chars, unable to tell it was truncated, and
  the half number / half email at the cut would leak.

## Three steps (`_scrub`, in order)

1. Remove emails / links first. Never digits first: deleting "123.456" inside an email breaks it so `[\w.+-]+@` no
   longer matches and the username / domain leaks.
2. Grouped numbers (`GROUPED_RE`): digit groups separated by spaces / hyphens / dots / parentheses (full-width dashes
   and parentheses, full-width period, ideographic full stop, middle dot, no-break space and runs of spaces all count,
   `GROUP_SEP`); the whole run counts as a number only if it totals ≥ `GROUPED_MIN` (6) digits.
   - Adjacent non-Chinese characters on both sides are removed with it (`_latin`: ASCII, Latin letters like é,
     digits): `CARD:1234-5678:QX7H`, `Réf123-456-789` go entirely (same whole-word rule as step 3; deleting only the
     digits would leave two account fragments). Stop at Chinese characters: never extend with `\S*` or hand a
     placeholder to step 3 — Chinese questions have no spaces and the whole sentence would be eaten. A half-width
     comma also counts as adjacent ("…4444,Amex" removes Amex too, as before).
   - Kept only if every word in the run looks like a date / price (`VALUE_RE`; split on whitespace and range dashes):
     "11-23 12.99", "11-23–12-01", "12.99 15.99". Mixed with ordinary digit groups, the whole run is judged together
     (never split per word: "+33 6 12.34 56.78" would sneak through via two "prices").
   - Runs before step 3 and on the whole run (never delete "5678" first and then look at the remaining "12 34").
3. Whole words containing 4+ consecutive digits (accounts, card numbers, years…; original rule).

Kept: date 11-23, price 12.99, multiplier 5x, thousands 1 500 / 10 000, "9:30 10:30", "11/23 12/01" (colon / slash are
not separators).

## Evaluation of existing solutions

- Candidates: (1) Microsoft Presidio (PII detection + masking); (2) scrubadub (Python text PII cleaning); (3) in-house:
  three-step regex + truncation code.
- Maintenance: (1) needs spaCy-style NLP models by default, run synchronously inside Elsa's process during store
  queries — large and slow to load; (2) recognizers are written for English text, and "how far adjacent characters
  extend" in space-less Chinese questions would still be custom; (3) ~80 lines, rules tied to Chinese questions,
  truncation points and date / price allowances in one place.
- License: Presidio MIT; (3) no new dependency.
- Security: all three run locally without network; (3) adds no heavy dependency to Elsa's process.
- Decision: build it — what matters are the code rules "judge groups as a whole run, stop at Chinese, truncate at a
  safe point, allow dates / prices only as whole runs"; existing libraries need large installs and these rules would
  still be custom.

## Source of truth and periodic checks

- Source of truth = header constants and comments in `src/gideon/deals/live.py` (this page only explains why). No
  periodic check: purely character rules, no external data.

## Deriving facts that change

- Nothing changes over time: threshold `GROUPED_MIN`, separators `GROUP_SEP` and allowed shapes `VALUE_RE` are code
  constants; do not copy their values into docs.

## Agent fallback

- No model: everything is code. The model receives the scrubbed question; scrubbing needs no fallback (a mistake = a
  red test).

## What may change / failure handling

- A new leaking form -> first add a red case to `GROUPED_LEAKS` / `CUT_TAILS`, then change `GROUP_SEP` / `_latin` /
  `VALUE_RE` / `cut`; over-deleting useful words -> likewise first add a keep case (`test_grouped_digit_scrub_keeps_*`).
- Known gaps in these rules: Chinese-username emails at the truncation point; invalid dates / "prices" with account
  labels being allowed; full-width Latin letters interrupting adjacent-character extension; truncation at a parenthesis
  leaving an account prefix; Chinese/English boundaries / "PS5" being dropped as a half word; thousands-space amounts
  like "1 500.00" being deleted.
