# Extracurricular / community course lookup (course_find)

## Motivation

Sam asked Elsa twice on a Saturday evening "does Mia still have skating at 12:45 this Sunday?":

- First answer: "no school on weekends per the school calendar, no fixed class schedule found", i.e. it was treated as
  a school class. Root cause: the school-domain keywords in `config/toolpick.toml` included 课 ("class"), so only
  `school.*` tools were offered; system-prompt rule 7 sent "regular classes" to `school.routine`, which checks the class
  timetable + school calendar and, finding nothing, has the model ask the family for the weekday.
- Second answer: it browsed only one week of the calendar around the date and said "probably not, not sure yet".
- The family calendar actually had a weekly Sunday skating series (Learn to Skate) starting a few weeks later.

The question was about a community class, not a school class.

## Approach (decided by code, no model calls)

`src/gideon/connectors/course_find.py`, config `config/course_find.toml`:

1. **Course name** `parse_question`: each `[[course]]` is one course with a list of names (滑冰 / 溜冰 / skating / skate …);
   English originals in `config/proper_nouns.toml` whose Chinese rendering contains one of the group's Chinese names are
   merged into the synonyms (e.g. Learn to Skate). Community class / extracurricular class / interest class / MyCity =
   generic; otherwise "X课" ("X class") -> X is extracted as the course name (filler such as "still have" / "this Sunday"
   removed). `school_words` in the question (school / EXS / Klasso / class label …) = explicitly a school class, not
   extracurricular; calling course_find with it is a parameter error (use school.routine). Do not add "teacher": a piano
   teacher is a teacher too. School words inside a registered course name (中文学校, Chinese school) do not count; an
   extracted "学校音乐" (school music) does. `school_too` courses
   (swimming: EXS has swimming too) named alone are not extracurricular questions; the school timetable is checked first.
2. **Which day** `ask_span` (Chinese phrasings): YYYY-MM-DD, 12月6日, today / tomorrow / day after, this Sunday / next
   Saturday / last Wednesday (week starts Monday: asking "this Sunday" on a Saturday = tomorrow), a bare "Sunday" = the
   nearest one from today, this week / next week / this weekend (ranges). "Every Sunday" asks about a pattern, not a day; "L3-5" is a level, not March 5.
3. **Search the family calendar** `find`: window = the asked date (or today) minus `days_back` (120) to plus
   `days_ahead` (180) days (if the date is far out, only around it), read once via HA (`calendar.read_range`, not
   `calendar.events`, whose 62-day cap guards model input and which carries drift diagnosis / agent fallback).
   Events whose title contains any course name are grouped into series by uid: start/end, weekday, time, location,
   previous / next, whether the asked day has one; first / last occurrence within 8 days of the window edge is marked
   "there may be more before / after". Generic queries also accept MyCity-created entries (uid `gideon-myr-`) and titles
   with 课 (class) / lesson / class (excluding those starting with EXS or containing 取消 / 停课 (cancelled / no class) /
   cancel). All-day entries have no time match. A start written as 安排:到达 / 到达X课 (arrangement: arrive / arrive at X
   class) is the arrival time: the answer says "arrive 11:40", and an asked
   time within 60 minutes after arrival counts as this lesson.
4. **MyCity registrations**: read-only local snapshot `~/.local/state/gideon/mycity/state.json` `cal` (course number ->
   title / uid / sessions); entries already in the calendar (same uid) are not double-counted; snapshot-only entries are
   merged as "registered via MyCity, not yet in the family calendar". No file = the watcher has not run yet.
5. **Mail**: only when calendar and MyCity have no match **and Alex is asking** (`ctx.actor == alex`, same rule as
   `gmail.read_thread`): search Gmail All Mail (read-only, reusing `services/gmail_watch/imapfetch.py`; X-GM-RAW only with
   course names registered in `course_find.toml`, last 365 days; fetch the 30 newest subjects, pick those that look like
   this course, keep at most 5). Unregistered names ("tax class", "curling class") are not searched = `unregistered`; never let
   arbitrary model-supplied words search Alex's mailbox. When Sam asks, the mail source is `owner_only` and the answer
   says Alex's mailbox is only searched when he asks. Chinese course names are not searched (registration mail is mostly
   English); connection / login failures are only noted in sources. A matching mail = subject contains the course name
   and is not a broadcast; body-only mentions / broadcasts still say unsure and report only a count. Never put subjects /
   senders in the result (would leak private mail when asked in a group).
6. **Answer** `answer_hint` (built by code, in Chinese): match on the asked day -> "yes: …12:45 「title」, at …"; none that
   day -> "no skating this Sunday (…): 「title」 only starts <date>, every Sunday 12:45–13:15, until <date>, at <venue>
   (per family calendar)"; no day asked -> each series' pattern and next occurrence. If the question has a time
   (`ask_time`: 中午12:45 / 下午3点半 / 3:45pm) and that day's lesson starts more than 20 minutes off -> "yes: … ballet, but
   not at 10:00, it's …11:40". "Next" uses the current
   time (`now`; asked in the evening, that morning's lesson counts as previous). A single occurrence says "only this one"
   (at the window edge: "only one in the searched range, there may be more"); intervals all multiples of 14 days say
   "every other <weekday>"; others say "irregular, N times"; never a blanket "every <weekday>". Lessons matching the asked
   time come first; `answer_hint` leads the result, `series` holds at most 8 groups (total in `series_total`). Location
   comes from the occurrence being discussed (not started -> first, ended -> last, ongoing -> next), so mid-term venue
   changes are not mixed up; the closing source cites what was used (snapshot-only -> "per MyCity registration", never a
   blanket "per family calendar"). Nothing found -> "not sure …: checked the family calendar …, MyCity registrations (…),
   mail (…), found nothing"; only then ask the family
   where they registered. `searched` is the same source list used by the school.routine contract.

Calendar unreadable = read capability failed (raise; never pretend there is no lesson); MyCity / mail failures do not
fail the whole lookup. Mail only catches `MAIL_ERRORS` (MailError / IMAP protocol / network / parse), the
`school.routine` calendar fallback only `CALENDAR_ERRORS`; other exceptions (code bugs) propagate, never swallowed by
`except Exception` as "unreadable".

## Exit-gate material

`prompt_block` / `check_reply` / `RETRY`: see `course-find-ops.md`.
Read-only family member profile: MyCity snapshot filtered by registrant, no Gmail search (`family-readonly.md`).

Wiring, options, source of truth, inference, fallback, future changes: see `course-find-ops.md` (split for the 8KB one-page limit).
