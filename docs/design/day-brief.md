# "What's on today" full-day brief

For "what are we doing today / tomorrow" questions, `gateway/daybrief.py` has code fetch all of calendar.events + school.day_status + cached entries for that day and build a fixed structure for the model. If the reply misses any event, or claims school is open on a non-school day, `bot.guard_brief` replaces the whole reply with a code template (no re-asking the model). On weekends `day_status` defaults to no school (unless the school calendar lists a make-up day). `calendar.events` does not merge multiple entries with the same name and time; it marks `duplicate_count`.

Thread context (summary + retrieved old snippets + cross-thread facts) comes from the NAS conversation memory: `bot.memory_for` / `remember` / `build_context`, see `docs/design/convo-memory.md`.

Learning fixed school classes: after `bot.remember`, Elsa threads call `school_know.learn_from_message`, recording weekly arrangements a family member mentions into the timetable + cross-thread facts; see `docs/design/school-know.md`.
