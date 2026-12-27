# doctor extended to Sam and grandma

> Home page `doctor.md`; code `src/gideon/doctor/family.py` + `run.CaseFlow`; tests `tests/test_doctor_family.py`.

When Sam or grandma asks something that turns out to need correcting, everything is reported to Alex through the Gideon system bot; they don't see it, they only get the corrected information.

## Path

- Same criteria as for Alex (`trigger.classify`, weak signals re-checked locally); who it is comes only from the bot-authenticated sender (`store.WATCHED`);
  in groups Elsa must be @-mentioned (grandma additionally only in registered groups). "Saying it again" is compared only with the person's own previous sentence.
- Bot side: the case carries the message they "replied" to; read-only-tier replies enter the turn ring only once really sent; follow-ups that don't say it is a family matter
  ("then when") are also checked against sources by thread.
- "That's wrong" said directly in the main chat (no thread): use the current text of their latest Q&A in the same chat within 30 minutes from the turn ring (`run.ring_thread`);
  only replies delivered before the complaint count, their earlier complaint turns don't; nothing recorded → send them nothing, the card tells Alex. If they "replied" to a message, that one is used.
- Time is that of their sentence (a reply delivered while queued doesn't count as seen); if the pointed message can't be read, no other is substituted.
- Once the corrected answer is decided: paged-out original text is still sent and checked; the same one is not sent twice; a resumed root-cause check is still under the daily cap.
- A clock time needs a source other than "school or not"; detail cards don't go via Bark; when sending / raising, the receipt is looked up by the same request_id.
- Replay (`doctor replay`) accepts only family members' DMs; dry-run sends neither answer nor card.
- Producing the corrected answer is its own graph `doctor-answer` (`family.AnswerFlow`, diagram in `doctor-graph.md`): one proxy lookup, bounced if unqualified,
  at most 3 model calls in total.
- Processing graph: … → cap → `fix` (corrected answer) → `send` (back to the original thread, no header, read back) → `consult` (root cause) → `file` (backlog item) → `finish` → `tell`
  (detail card, category `doctor.family`: the system bot DMs Alex verbatim). ⛔ Never return item ids / root cause to the asker.
- Two material sets: the `fix` model sees only what the asker could see anyway (thread, that turn's record, read-only capabilities queried as them), ⛔ no backlog / feature cards;
  the root-cause step is separate and feeds only the backlog and Alex's card.
- What can be looked up for them: doctor allowlist ∩ grandma's read-only tier; Sam in DM the whole allowlist, in groups only school-public items (family-calendar entries of the school calendar removed).
  The executor enforces by identity too. Grandma's step is offline. The turn record is only their own turn, limited to the same scope.
- Questions grandma would be refused anyway (privacy / asking to change something) get no new answer; answers containing adults' whereabouts / money are bounced.
- Code checks the output (`family.problems`): correction wording / item ids, claiming to have changed something, asking for materials, contradicting the school calendar, giving a time for a family matter not found → bounced.
  Evidence is only what was read live now; a day the school calendar hasn't published / has unrecognized notes is no conclusion, and "school or not" is not evidence for class times; "tomorrow" is relative to the asking day.
- "The later reply already answered correctly" needs the original sentence quoted from that reply; "let me check again" doesn't count.
- Send state is in the case's `fix.state`: after `sending` ⛔ no resend (even if unknown, still check root cause and tell Alex).
- No answer produced (attempts exhausted), no root cause, item stuck, daily cap, sentence not found in the thread: nothing is sent to the asker, Alex's card is still sent stating it didn't finish.
- Before the detail card the case records `pending_tell`: a mid-way death is resent next round; certainly not sent → retry with a new request_id, unknown ⛔ no resend.
- Backlog filing as for Alex: DMs queue by severity, group threads only file without queueing; notes tag the asker. Mistake-book samples are tagged `actor` (`family.record_mistake`).
  Conversation memory still doesn't record grandma.

Grandma's chit-chat / general knowledge is left to the model: see `family-readonly.md`.

## Off-the-shelf evaluation

- Candidates: (1) branches in the same graph (chosen); (2) a separate graph / service for family members; (3) the bot process self-evaluates each turn and changes its wording directly.
- Maintenance: (1) reuses dedup, caps, resume, filing; (2) two sets to keep aligned; (3) slows every turn and the model grades itself.
- License / security: no new dependency; in (1) the asker step and root-cause step get separate material, the privacy boundary is fenced by code.
- Conclusion: build it — existing parts suffice, only two prompts and three nodes more.

## Source of truth and periodic checks

Cases are in server `<state dir>/doctor/cases.json` (`actor` / `fix` / `ctx` / `told`); `bin/gideon-dev doctor list|show`.

## Deriving changing facts

Who is in which tier comes from `config/actors.toml`; school or not is read live from the school calendar; names and forms of address only in `store.py`.

## Agent fallback

`fix` cloud chain all failing or always unqualified → retry, at the limit record "none produced", ⛔ never send half a sentence; root cause as usual via `run.consult`.

## What may change / failure handling

Adding a family member: add to `store.FAMILY` / `NAMES` and `actors.toml` together. If an asker receives wording they shouldn't, add it to `family.FORBIDDEN_RE` with a case.
