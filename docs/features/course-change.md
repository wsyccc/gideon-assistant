+++
id = "course-change"
title = "Class / closure changes → family calendar (generic subgraph)"
summary = "Class / closure / time-change notices from any source (Gmail / chat / Klasso / EXS / school calendar / MyCity / institutions): extract → match → decide → act → readback → notify; decided by the other side + certain date + unique match writes via the executor and notifies after (with undo), ambiguity gets a decision card."
expert = "gideon-calendar"
paths = ["services/course_change/**", "config/course_change.toml"]
design = ["docs/design/course-change.md", "docs/design/course-change-cards.md", "docs/design/course-conflict.md",
          "docs/design/course-clash-card.md"]
tests = ["services/course_change/test_core.py", "services/course_change/test_flow.py", "services/course_change/test_cards.py",
         "services/course_change/test_conflict.py"]
+++
- New lessons / times pass `conflict.gate` before entering the calendar (shared by three paths, ⛔ no per-path copies); on a clash nothing is written, a course-clash card is sent.
- One set of criteria: sources only write an extract adapter (`flow.run(notice, deps)`), ⛔ no own "decided or not / which to change".
- "Decided" is judged by code `core.check` (quote in the source, date / time in the source, no "maybe / TBD"); ⛔ don't trust the model's certain.
- Auto-write also requires the source to be the institution's own (`core.vouched`: trusted / source gives a course key / sender or `org` has a registered institution name); new adapters must fill `org` or `course`, else always a card.
- Matches only within calendar keywords of courses registered in `config/course_change.toml`; registered but 0 series / >1 affected series → ask; 0 affected → no change.
- request_id comes only from event identity (`course-chg:<op>:<uid8>:<original start>`): the same change from several sources writes once (executor replay), replays don't notify; the dedup key includes that occurrence's original time.
- Undo / decision threads use `decidegraph` (NAS PG checkpoint); feishu-bot forwards button callbacks to `cards.handle_action` (wiring belongs to gideon-dev).
