# Course / cancellation changes → the family calendar updates itself (shared subgraph)

> Wherever a confirmed class or cancellation notice is found (community class announcement, calendar, Gmail), if the date is
> certain the calendar is updated, through a LangGraph: **certain changes are written directly and reported afterwards (with
> undo)**; only ambiguous ones are asked. Code `services/course_change/` (`core.py` pure rules, `flow.py` main graph,
> `cards.py` decision / undo threads, `extract.py` model extraction); config `config/course_change.toml`; feature card
> `docs/features/course-change.md`; tests `services/course_change/test_*.py`.

## One subgraph; each source only adapts extraction

Sources (Gmail caldiff, conversation threads convo_cal, Klasso / EXS announcements and school calendar school_watch, MyCity
community classes, after-school providers) only wrap the text as a notice and call `flow.run(notice, deps)`, ⛔ no rules of
their own:

```
notice = {source, ref, sent(YYYY-MM-DD), subject, text, sender, org?, course?(registered course key), label?, category?,
          changes?(given directly by structured sources), trusted?(structured source of truth: quote / date not checked)}
```

<!-- flowgraph:course-change -->
```mermaid
graph TD
    START --> extract
    act --> readback
    ask --> END
    conflict -.-> ask
    conflict -.->|auto| act
    conflict -.->|nothing| END
    conflict -.->|retry| END
    decide -.-> ask
    decide -.->|auto| conflict
    decide -.->|dry| END
    decide -.->|nothing| END
    extract -.-> match
    extract -.->|failed| END
    extract -.->|none| END
    match -.-> decide
    match -.->|unreadable| END
    notify -.-> ask
    notify -.->|end| END
    readback -.-> ask
    readback -.-> notify
    readback -.->|dup| END
```

- **extract**: given `changes` are normalised; otherwise extracted through the runner (`extract.py`; the model returns only
  course / type / date / time / verbatim quote / decided or not). All three tiers failing → ends `extract_failed` (the source
  retries the item next round, ⛔ not treated as no change). Types: `cancel` / `cancel_range` / `move` / `add`.
- **match**: reads the family calendar `read_pad_days` around all dates (62-day chunks), unreadable → ends; each item through
  `core.plan_change`:
  - Code gate `core.check` (⛔ the model's certain is not trusted): the quote is in the text; its sentence has no "可能 / 待定 /
    may / TBD…" (`TENTATIVE`; the month in "May 5 / May 10th / 3rd of May" does not count); the date (both ends of a range, the
    second of "November 10-13" / "10月10日至12日" too) is in the text, with the year nearest the send date; new times of a move /
    add and any stated old time are in the text; range not inverted, ≤ `range_max_days`; all within `window_days`. Trusted
    sources only need decided + complete dates.
  - Course `core.courses_for`: a `course` key from the source is final; else the model's course name (registered organisation
    names / calendar keywords), else the source organisation / sender.
  - Against the calendar `core.target`: calendar series matching the course keyword (⛔ `gideon-schoolday-*`); **0 series →
    ask**; series falling on the date (original date = recurrence_id in local time): **0 → unchanged (not affected)**, **>1 →
    ask**, one → write plan. Past occurrences are skipped; one-off events are not changed automatically (ask); a stated old time
    not matching that day's class → ask; a move checks whether the target day has passed; already at the new time → unchanged;
    an add with the same class that day → unchanged, overlapping at another time → ask.
  - Sender check `core.vouched`: auto also requires the source to be the provider's own (trusted / source-given course key /
    sender or `org` contains each course's registered organisation name); third parties, forwards, impersonation → ask (⛔
    injected instructions must not change other courses).
  - Each item ends as auto (certain + date certain + unique hit) / ask (ambiguous or mismatched, with a write plan if possible)
    / noop. Unaffected noops are silent only if they "passed the code gate" or "are merely undecided"; noops failing the text
    check (quote / date / time may be miscopied) are still reported (⛔ never miss a real cancellation).
- **decide**: auto plans are deduped (series uid + that occurrence's original date and time + change type; two classes on one day
  are not merged); one notice stating two changes for a key → ask. dry-run (`Deps.write=False`) only judges.
- **conflict**: adding a class / moving to a new time first passes `conflict.gate`, see `course-conflict.md` ("sources").
- **act**: each write goes through the executor (`cancel_occurrence` / `move_occurrence` / `create_event`, request_id
  `course-chg:<op>:<uid8>:<original start>`, adds `course-chg:add:<course key>:<start>`; ⛔ with the source), whose write graph
  reads back (`executor-writeflow.md`).
- **readback**: by receipt: newly written → notify + undo; **executor replay** (another source / earlier round wrote it) →
  silent; unknown → report "⛔ do not resend", no undo; failed (before the side effect / rejected because parameters differ =
  two sources disagree) → decision card.
- **notify**: after-the-fact notice (class = notice.category or `[notify].default` = `gmail.course`; Elsa posts in the
  「Mia课程通知」 (Mia course notices) group = Alex + Sam; request_id from a hash of this batch of writes), newly written ones get
  an "undo" thread. **ask**: plannable ones open a decision thread; mismatched ones (0 / several series, unclear date) push one
  line: unsure, unchanged, please check.

## Decisions / undo / dedup

Two decidegraph threads (`course-ask`, `course-undo`, in `cards.py`) and multi-source dedup: `course-change-cards.md`.

## Running by hand

`bin/gideon-python services/course_change/flow.py --text-file <body> --subject … --sender … --sent YYYY-MM-DD [--today …]`:
dry-run by default (real calendar + model, prints only); `--write` writes. Server only.

## Existing options evaluated

- Candidates: (1) LangGraph subgraph + `decidegraph` + executor writes; (2) per-source rules; (3) calendar rule engines
  (iCloud has none; Google Apps Script would mean moving the calendar).
- Maintenance: (1) one rule set, every edge tested; (2) four sets drift; (3) new source of truth.
- License: MIT, already in requirements-runtime.txt, no new dependency.
- Security: writes only through the executor; the text is untrusted data for extraction only (declared in the prompt,
  credential links masked by `actionlinks.mask_private`); buttons accept only Alex.
- Conclusion: in-house — nothing off the shelf reads this repo's courses and calendar series.

## Sources of truth

Courses = `config/course_change.toml`; calendar = iCloud family calendar (calendar.events); write results = executor receipts;
decision / undo progress = PG threads. Check `bin/gideon-dev graph status`: interrupted `course-ask` / `course-undo` = cards
not tapped (normal; an expired undo card does nothing).

## Deriving facts that change

Read window, undo validity (write day + `undo_days`), range and window limits are computed from config; ⛔ no concrete
dates in docs.

## Agent fallback

The model is used only in extract (`course-change` in `config/agent_uses.toml`); all tiers failing → `extract_failed`, the
source retries, ⛔ never guess from keywords and write. Decided / which one to change is all code; undecidable → ask Alex.

## What may change / what to do on errors

- New course / provider: add a `[[course]]` (organisation names + calendar keywords); several series for one course → it asks;
  merge the series or pass a `course` key from the source.
- Undoing a cancellation makes a one-off occurrence (nothing restores EXDATE).
- Migrating a source: only a notice adapter + replay test; delete the old confirm card / rules.
