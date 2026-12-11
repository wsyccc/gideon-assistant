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
