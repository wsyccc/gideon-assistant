# Elsa answer-card format

> Split out of `plain-reply.md` (one-page limit). Code: `src/gideon/plainout.py` (`answer_gate` section), `lark_render.py`, `gateway/agent.py` (missing-link bounce), `services/feishu_bot/bot.py::exit_text`.

Problem: a simple how-to question ("how do I donate to the school again?") came back with a canned "got it, processing" line, a card titled "Elsa", an alert-style body ("Conclusion (not a fault…) / What happened / What you need to do") with a folded "Details" panel, and only "go to the website and click DONATE" -- no link. Design decision: **a Q&A answer is not an alert**.

- Exit routing (`bot.handle_event.say`): Elsa's answers (not the system bot, not deal answers) go through `answer_gate`; the system bot / notification threads /
  deal answers (the deals gate checks the three-part form) / `notify.owner_push` pushes keep the three-part `gate`.
- Check `answer_problem` (code): rejects the section headings "conclusion / what happened / what you need to do", "details:" lines, "not a fault / not a problem /
  no fault" (`NOFAULT_RE`; "running normally" may be the actual answer, so it passes -- don't mention faults when there are none), internal wording, technical identifiers
  (addresses and dates like 12/8 don't count). If the body exceeds `SUMMARY_MIN_LINES` lines, the first paragraph must be a summary (not a heading / list / table).
- Failing -> code first converts via `answer_template` (headings become plain paragraphs; a "what you need to do: nothing" line is dropped; "details:" becomes a `## Details` section;
  short clauses that only say "no fault" are dropped whole, while sentences carrying other facts are kept verbatim (deleting a few words could invert the meaning); technical identifiers removed). If the
  result passes, send it without waiting for the model; only if conversion fails (e.g. it opens with a long list) does `plainify(judge=answer_problem, prompt=ANSWER_PROMPT)`
  rewrite tier by tier (no facts / links added or removed); still failing -> send the code-converted version.
  Lost links / backlog ids are restored (`keep_links` / "related backlog:"), and pending drafts are kept verbatim, as in `gate`. `say` and the restart re-send of confirmation results share
  `bot.exit_text` (the execution record stores `answer`), so the same source text yields the same body = the same dedupe key.
- Card title: `with_title` ensures the first line is `# Title` (if the model wrote none, or an empty one like "Elsa / Reply", `title_from` derives a summary from the first sentence,
  ≤ `TITLE_MAX` chars); one-sentence short answers get none. `lark_render`: a first-line `# Title` -> always a card, title moved to the header and removed from the body (titles over 60 chars or with links stay in the body);
  cards without a title line also derive one from the body -- never a hard-coded "Elsa / Gideon".
- Folding: `lark_cards.panel` expands by default when it fits (≤ `FOLD_CHARS` chars) and folds only when too long; same for "evidence / details" in alert cards.
- Links: if an answer tells the user to do something on a web page ("go to the site and click X / fill the form on the donation page") without an address (`link_missing`) -> `agent.handle`
  (lark_style=elsa) bounces once and adds the web.search tool, asking for the real address as `[text](https://…)`, or to say plainly it couldn't be found; if still missing, send as is.
  "Has an address" checks the line mentioning the page and its immediate neighbours (not any homepage link anywhere). A newly added address must appear in full (not as a substring) in content read
  this turn (question / context / tool results; `unseen_urls`), and the first draft's multi-digit numbers must not be lost nor new unseen numbers introduced (`retry_drift`);
  otherwise send the pre-bounce version. The link round gets read-only tools only (write capabilities removed); timeout / round limit / leaked tool-call text / model failure also send the pre-bounce version.
  "Link not found" only concerns that one spot. `urls` truncates "[text](url)(note)" at `)(` (otherwise a restored link swallowed into `)(` was judged fabricated).
- Verified on the server (real model / executor / Feishu thread reads, outbound captured, not sent): replaying the donation question -> only an emoji reaction, one reply;
  card titled "How to donate to EXS", no folded panel, "go to the Support EXS page and click DONATE" with a portal.exampleschool.example link.
  The rewrite stage cannot add links (rewrites may not add links), so this lives in the generation stage.
- Prompts: `lark_render.ANSWER_GUIDE` (Elsa only) covers title / summary / paragraphs / links; `GUIDE` no longer says "details: … get folded".
- Locked by: `tests/test_plain_answer.py`, `services/feishu_bot/test_plain_gate.py::test_elsa_answer_is_one_titled_card_not_alert_format`,
  `services/feishu_bot/test_idle_sell_bot.py::test_slow_turn_only_reacts_no_ack_text`.

## Conversation replies never use the template

Rule: replies answer what was actually asked; the templates are only for what he asks to be looked up. The failure this prevents: the deals gate rejects one phrasing of a good answer and replaces the whole reply with a code card (same method card / offer list for every follow-up) wrapped in the three-part format.

- Exit (`bot.say` / `exit_text`): all conversation replies — Elsa, deals answers, system bot — go through the Q&A gate `answer_gate`; the deals gate only acts as `check` on the facts of the rewrite.
  The three-part format stays only for proactive alerts / notification cards (`notify.owner_push` via `plainout.gate`) and system plans delivered verbatim (`exact_delivery`). Code-built three-part text
  (`sysbot.reply3` etc.) is turned into paragraphs by `answer_template`, ⛔ never model-rewritten; 「细节:〔O12〕链接」 (details) becomes 「来源:〔O12〕链接」 (source), which the deals gate's `DETAIL_RE` accepts.
- False positives fixed in `deals.gate`, fact checks unchanged: repeating numbers from his question (`asked_nums`) isn't adding numbers; method (forum play) lines aren't compared verbatim
  (status / date / amount / link still checked); with a single item, "follow the steps above" refers to it; saying "not in the KB / not what you asked about" no longer forces listing unrelated entries
  (`MISMATCH_RE`), and such sentences and `# title` lines without offer wording aren't compared verbatim; a detail drilled into first isn't overwritten by the short version from a later list lookup.
- `RETRIES` = 2; still failing → `direct_fallback`: say honestly that nothing verified in the KB answers this + live-search progress if running + the most relevant id (with source), ⛔ never a whole method card / offer list.
  Code answers for tracking / buy planning / glossary / price comparison already answer the question and are unchanged. `RULES` / `RETRY` now say "answer what he asked; answer is only material".
- Still a code card: the `render` that `deals_down` composes when Qwen is unavailable (no model to answer; goes through the Q&A gate, which strips the three labels).
- Locks: `services/feishu_bot/test_reply_no_template.py` (two replays, fallback shape, alert cards unchanged), `test_deals_bot.py`, `test_sysbot_onereply.py`.
