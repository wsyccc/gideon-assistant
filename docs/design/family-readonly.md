# Read-only family member profile: grandma asks Elsa about Mia

Requirement: read-only; everything about Mia may be read, nothing else. Code: `src/gideon/readonly.py` (criteria),
`services/feishu_bot/familyread.py` (conversation graph), `config/actors.toml [[profile]]` (list).

## What it can and cannot do

- Can: DM Elsa, or @Elsa in the 「EXS」 group and the 「Mia课程通知」 (Mia class notices) group, to ask about school days and holidays, classes, school notices and Mia's entries on the family calendar.
- Cannot: any write, backlog / account pool / hosts / deals / selling / mail / money / who is home / web search. Reply 「这个要问 Alex」 (ask Alex about that).
- Small talk and general knowledge (cooking, solar terms and the like) goes to the model, offline.
- In groups without @Elsa, other groups, and the system bot: no reply. Clicking confirm / decision cards: no permission. Photos and files: reply 「打字问我」 (type your question), nothing enters any inbox.
- Her words don't enter conversation memory or gap records. doctor does look: when she is unhappy with an answer she only gets the corrected answer, details go to Alex only, and the mistake book samples it with a tag
  (`doctor-family.md`).

## Three layers of blocking (all in code)

1. Identity: grandma has `can_invoke = false`. `identity.actor_for_principal` refuses by default; only the executor, the bot's read-only branch and
   `agent.handle` with a `persona` pass `readonly_ok`. New entry points are closed by default.
2. Executor: a capability not in the profile's `capabilities`, or not `kind=read` → rejected 「这个要问 Alex」. Listing a write capability fails config validation.
3. Data: `calendar.read_range` keeps only Mia-related family calendar entries (`readonly.shows`): those naming her; not those naming an adult without naming her;
   the rest must match the profile's `event_keywords` — only specific class names (「钢琴课」, piano class) and school terms,
   ⛔ never words household matters also use such as 「放假」 (holiday), 「学校」 (school) or "painting", so ⛔ the whole class list is not used directly. `course_find`'s MyCity
   snapshot is matched by **registrant** (only those registered for Mia) and Gmail is not searched.

Entries recognized only by a registered word (title without her name) have their notes removed.

Steps inside read capabilities that write shared data on the side are off for her: `school.routine` only reads the existing timetable (`readonly.restricted`) without extracting and writing, and the extracurricular /
school calendar lookups it calls also follow the list (`readonly.allows`); `school.cache_search` does not convert images on the spot; searching still caches fetched notices.
School content is not filtered by class (the scope given: all `school.*` queries / searches, there is only one child). The model client does not inject the full capability catalog for her. Her calls never replay old receipts; errors reading the calendar / school calendar start no agent judgement and push nothing to Alex.

## Graph

<!-- flowgraph:family-read -->
```mermaid
graph TD
    START --> screen
    down --> finish
    finish --> END
    gather -.-> finish
    gather -.-> local
    local -.-> down
    local -.-> finish
    screen -.-> finish
    screen -.-> gather
```

- `screen`: not text → canned reply; asking to change something (`wants_write`) or an obviously off-limits topic (mail / backlog / account pool / deals / money / who is home,
  `OFF_TOPIC_RE`) → 「这个要问 Alex」 without calling a model.
- `gather`: a date in the message → read `school.day_status` and that day's calendar through the executor (as grandma); only a **whole-sentence** school-or-not question is answered directly by code
  (with a second question it goes to the model); a mismatch between family and school calendar is stated; unrecognized school calendar labels, or not yet published for that day → say it is unsure. School questions also read higher-priority cached sources through the executor.
- `local`: local model with only the profile's capabilities, system prompt asks for simple, spoken Chinese; on child / school matters (`family_data`, also if the reply mentions them), stating times / teacher notices
  without having read anything (empty results don't count) is not sent and goes to `down`; guesses the cloud review marks `sure=false` are not accepted. General questions can be answered without sources (tool-less cloud fallback).
- `down`: local didn't finish → `downflow` (cloud runs the profile's read-only capabilities → tool-less cloud → canned code sentence); both cloud tiers set `no_search`.
- `finish`: claiming "noted it for you" → replaced by the refusal; contradicting the school calendar on school-or-not → replaced by the calendar sentence; confirmation-style promises are removed;
  after the plain-language gate (code template only, ⛔ no model rewrite) it is **checked again** and sent exactly as checked. The mistake book does not collect her words.

## Changing the list / adding a person

Adding a capability: edit `[[profile]].capabilities` and `ALLOWED` in `tests/test_readonly_profile.py`. Only add read-only capabilities whose results concern Mia only
(anything reading the family calendar must go through `read_range`). Adding a person: give the actor a `profile` and a principal, keep `can_invoke` false.

## Existing options evaluated

- Candidates: (1) the Feishu app's visibility / permissions; (2) an RBAC library (casbin, oso); (3) an allow-list from config checked in the executor.
- Maintenance: (1) only on/off for the whole app, no read/write split; (2) a policy language and another dependency for "one profile × capability list"; (3) a few dozen lines, same validation as capability registration.
- License / security: (2) is Apache-2.0, usable but one more dependency to patrol; (3) no new dependency, no outbound calls, default deny.
- Decision: our own — the need is a single allow-list and the executor is already the only entry to all capabilities.

## Source of truth and periodic checks

The list, groups and calendar words live only in `config/actors.toml`; class names only in `config/course_find.toml`. New read-only capabilities are not given to her by default, so no periodic review.

## How changing facts are derived

School or not is read from the school calendar each time (`school.day_status`), classes and notices from the calendar / school cache; nothing derived is stored.

## Agent fallback

The model only puts what was read into plain words; permission, refusal and school-day conclusions are decided by code. All models down → the code sentence or 「这会儿没查到」 (couldn't find it right now).

## What may change / what to do on errors

- A new class title of Mia's without 「Mia」 → she can't see it: add the class name to the profile's `event_keywords`.
- The change-something criterion misses: there is no write tool and the executor refuses, at worst the model says it can't help. A question wrongly blocked: fix `wants_write` and add a case.

## Live test

School-or-not, recognition of @ in registered groups / not in others, refusal to add calendar entries, and executor refusal of writes, mail and backlog were correct. Two problems found were fixed: a mail question searched for minutes before 「没查到」 → now refused before the model;
an all-day event's `end` is exclusive, so the model counted a break one day long → events she reads also carry `last_day_inclusive`.
